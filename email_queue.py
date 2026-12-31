# ---------------------------------------------------------------------------
# Email Queue endpoints
# Handles consultant email queue management
# ---------------------------------------------------------------------------
import os
import traceback
import uuid
import math
import asyncio
from fastapi import UploadFile, File

from typing import Optional, List
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, and_

from database import get_db
from auth import get_current_user
from models import User

router = APIRouter()

# Email text shown under the subject in the Email Queue list.
CONTENT_PREVIEW_CHARS = 400


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

def _normalize_cc(raw: Optional[str], exclude: list) -> str:
    """Validate, lowercase, dedupe a comma/semicolon separated CC list.
    Drops From/To addresses. Raises 400 on a bad address or >10 recipients."""
    import re
    skip = {(e or "").strip().lower() for e in exclude}
    out, seen = [], set()
    for part in re.split(r"[;,]", raw or ""):
        e = part.strip().lower()
        if not e or e in skip or e in seen:
            continue
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", e):
            raise HTTPException(status_code=400, detail=f"Invalid CC email: {e}")
        seen.add(e)
        out.append(e)
    if len(out) > 10:
        raise HTTPException(status_code=400, detail="Too many CC recipients (max 10).")
    return ",".join(out)


# An email in one of these will be, or is being, sent.
OPEN_STATUSES = ("QUEUED", "PROCESSING", "SENDING")
# Written by the cron worker (email_queue.py there): keep both in step.
MAY_BE_SENT_PREFIX = "This may already have been sent"
SENT_UPDATING_PREFIX = "Sent. Updating the application"
RETRY_WAIT_PREFIX = "Waiting to retry"
OPEN_EMAIL_INDEX = "uq_email_queue_open_application"


async def ensure_open_email_index(engine) -> None:
    """At most one open email per requirement and consultant, enforced by the
    database. Idempotent; never raises. Cannot be created while duplicates are
    still open: that is printed, and it is tried again at the next start."""
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import text
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            await conn.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {OPEN_EMAIL_INDEX} "
                "ON email_queue (requirement_id, consultant_id) "
                "WHERE requirement_id IS NOT NULL AND status IN ('QUEUED', 'PROCESSING', 'SENDING')"
            ))
    except Exception as exc:
        print(f"[email-queue] WARNING: {OPEN_EMAIL_INDEX} was not created, "
              f"are there duplicate open emails? {exc!r}")


async def _lock_application(db, requirement_id, consultant_id) -> None:
    """Hold this requirement + consultant until the request commits, so of two
    simultaneous sends the second one sees the first (PostgreSQL only)."""
    from sqlalchemy import text
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"rap-apply:{requirement_id}:{consultant_id}"},
        )


async def add_open_email(db, item, detail=None) -> None:
    """Add a new queue item. The unique index is the last guard against a
    duplicate: answer 409 instead of a server error."""
    from sqlalchemy.exc import IntegrityError
    try:
        async with db.begin_nested():
            db.add(item)
    except IntegrityError as exc:
        if OPEN_EMAIL_INDEX not in str(exc):
            raise
        raise HTTPException(status_code=409, detail=detail or "This application is already in the email queue.")


async def _assert_not_already_applied(db, requirement_id, consultant_id, consultant_name=None,
                                      detail=None, retry=False):
    """409 if THIS consultant already has a SENT application (or a send still
    queued) for THIS requirement. The check is per (requirement_id, consultant_id):
    other consultants on the same requirement are unaffected, and FAILED
    applications can still be retried.

    A new application takes a lock that lasts until the request commits, so call
    this in the same transaction as the insert. It is also refused while the
    last email may already have gone out: only a deliberate Retry sends that
    one again. `retry` skips both (the unique index guards retries)."""
    if not requirement_id or not consultant_id:
        return
    from models import Application, EmailQueue
    if not retry:
        await _lock_application(db, requirement_id, consultant_id)
    sent = (await db.execute(
        select(Application.id).where(
            Application.requirement_id == requirement_id,
            Application.consultant_id == consultant_id,
            Application.status == "SENT",
        ).limit(1)
    )).first()
    queued = None
    if not sent:
        queued = (await db.execute(
            select(EmailQueue.id).where(
                EmailQueue.requirement_id == requirement_id,
                EmailQueue.consultant_id == consultant_id,
                or_(
                    EmailQueue.status.in_(OPEN_STATUSES),
                    # Sent a moment ago; the application is about to say so.
                    and_(EmailQueue.status == "SENT", EmailQueue.status_text.like(f"{SENT_UPDATING_PREFIX}%")),
                ),
            ).limit(1)
        )).first()
    if sent or queued:
        who = consultant_name or "This consultant"
        raise HTTPException(
            status_code=409,
            detail=detail or f"{who} has already applied to this requirement. Select a different consultant.",
        )
    if not retry:
        unsure = (await db.execute(
            select(EmailQueue.id).where(
                EmailQueue.requirement_id == requirement_id,
                EmailQueue.consultant_id == consultant_id,
                EmailQueue.status == "FAILED",
                EmailQueue.status_text.like(f"{MAY_BE_SENT_PREFIX}%"),
            ).limit(1)
        )).first()
        if unsure:
            raise HTTPException(
                status_code=409,
                detail="The last email for this application may already have been sent. Check the Gmail "
                       "Sent folder. If it is not there, use Retry on the Email Queue page.",
            )


class EmailQueueCreateRequest(BaseModel):
    consultant_id: Optional[int] = None
    requirement_id: Optional[int] = None
    from_email: str
    to_email: str
    cc_email: Optional[str] = None
    subject: str
    content: Optional[str] = None
    attachments: Optional[List[str]] = None

    @field_validator('requirement_id', 'consultant_id', mode='before')
    @classmethod
    def zero_to_none(cls, v):
        """Frontend sends Number('') = 0 for unset IDs — treat 0 as None."""
        if v == 0 or v == '' or v is None:
            return None
        return v

    @field_validator('from_email', 'to_email', mode='before')
    @classmethod
    def validate_email_format(cls, v: str, info) -> str:
        import re
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{info.field_name} is required and cannot be empty.")
        clean_v = v.strip().lower()
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", clean_v):
            raise ValueError(f"Invalid email address for {info.field_name}: '{v}'")
        return clean_v

    @field_validator('subject', mode='before')
    @classmethod
    def validate_subject(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Subject cannot be empty.")
        return v.strip()


class EmailQueueStatusUpdate(BaseModel):
    status: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Minimum gap between two emails from the same sender (anti-spam).
# Override with the ANTI_SPAM_DELAY_SECONDS env var.
ANTI_SPAM_DELAY_SECONDS = int(__import__("os").getenv("ANTI_SPAM_DELAY_SECONDS", "10"))


async def calculate_next_scheduled_at(db: AsyncSession, from_email: str) -> datetime:
    """
    Calculates the next available scheduled_at timestamp for a given from_email.
    Enforces a mandatory anti-spam delay (ANTI_SPAM_DELAY_SECONDS) between consecutive emails sent from the same sender email.
    Checks both EmailQueue and Application tables for any recent sends/schedules.
    If no prior email was scheduled/sent for this from_email within the delay window, returns current UTC time.
    Otherwise, returns max_previous_time + the delay.
    """
    from datetime import datetime
    from models import EmailQueue, Application, Consultant
    from sqlalchemy import text
    import hashlib

    norm_from = from_email.strip().lower()

    # Acquire transaction-level advisory lock to serialize concurrent enqueues for the same sender (PostgreSQL only)
    from database import DATABASE_URL as _DB_URL
    if _DB_URL.startswith("postgresql"):
        email_hash = int(hashlib.sha256(norm_from.encode('utf-8')).hexdigest()[:16], 16)
        if email_hash > 9223372036854775807:
            email_hash = email_hash - 18446744073709551616
        await db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": email_hash})

    now_utc = datetime.now(timezone.utc)

    # 1. Check max scheduled_at or created_at in EmailQueue for this sender (including PROCESSING)
    stmt_eq = (
        select(func.max(func.coalesce(EmailQueue.scheduled_at, EmailQueue.created_at)))
        .where(
            func.lower(EmailQueue.from_email) == norm_from,
            EmailQueue.status.in_(["QUEUED", "SENT", "PROCESSING", "SENDING"]),
            # An email waiting for a retry (up to 45 minutes away) must not
            # hold up this sender's new emails. The worker keeps the gap when
            # the retry goes out.
            ~and_(
                EmailQueue.status == "QUEUED",
                func.coalesce(EmailQueue.status_text, "").like(f"{RETRY_WAIT_PREFIX}%"),
            ),
        )
    )
    res_eq = await db.execute(stmt_eq)
    last_eq_time = res_eq.scalar()

    # 2. Check max sent_at or created_at in Application table for this sender
    stmt_app = (
        select(func.max(func.coalesce(Application.sent_at, Application.created_at)))
        .join(Consultant, Consultant.id == Application.consultant_id)
        .where(
            func.lower(Consultant.email) == norm_from,
            Application.status == "SENT"
        )
    )
    res_app = await db.execute(stmt_app)
    last_app_time = res_app.scalar()

    times = [t for t in (last_eq_time, last_app_time) if t is not None]

    # Base reference floor is (now - 5 minutes)
    reference_time = now_utc - timedelta(seconds=ANTI_SPAM_DELAY_SECONDS)

    if times:
        last_time = max(times)
        if last_time.tzinfo is None:
            last_time = last_time.replace(tzinfo=timezone.utc)
        reference_time = max(reference_time, last_time)

    return reference_time + timedelta(seconds=ANTI_SPAM_DELAY_SECONDS)


async def _assert_email_queue_access(db: AsyncSession, current_user: User, item) -> None:
    """
    BUG FIX: get/update-status/delete on a single email-queue item had NO
    ownership or role check at all — any authenticated user could view,
    change the status of, or delete ANY other consultant's queued
    application email just by knowing the item id. list/create already
    scoped correctly by role; this brings the single-item endpoints in
    line with that same scoping.
    """
    from models import Consultant, RecruiterConsultant
    if current_user.role == "ADMIN":
        return
    if current_user.role == "RECRUITER":
        # SE-10: same scope as the list (assigned consultants), plus emails
        # this recruiter sent, since recruiters may apply for anyone.
        if item.sent_by_user_id == current_user.id:
            return
        assigned = (await db.execute(
            select(RecruiterConsultant.id).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == item.consultant_id,
                RecruiterConsultant.is_active == True,
            ).limit(1)
        )).first()
        if assigned:
            return
    if current_user.role == "CONSULTANT":
        result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        consultant = result.scalars().first()
        if consultant and item.consultant_id == consultant.id:
            return
    raise HTTPException(status_code=403, detail="Insufficient permissions for this email queue item.")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post("/api/consultant/email-queue")
async def create_email_queue(
    body: EmailQueueCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add email to queue."""
    if body.attachments is not None:
        body.attachments = await _check_new_attachments(db, current_user, body.attachments)  # SE-1

    from models import EmailQueue
    from models import Consultant
    from sqlalchemy import select as sa_select

    consultant_id = None

    if current_user.role == "ADMIN":
        if body.consultant_id:
            # Admin provided consultant_id explicitly — verify it exists
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.id == body.consultant_id,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if not consultant:
                raise HTTPException(status_code=404, detail="Consultant not found.")
            consultant_id = consultant.id
        else:
            # Admin didn't provide consultant_id — try to resolve from user's email
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.email == current_user.email,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if consultant:
                consultant_id = consultant.id
            else:
                # BUG FIX ("application for Ram Babu sent out under a
                # different person's name/from-address"): this used to
                # fall back to whichever ACTIVE consultant happened to
                # come back first from an unordered `.limit(1)` query —
                # a completely arbitrary person, unrelated to whoever the
                # admin was actually applying for. Combined with
                # valid_from_emails below always allowing the admin's own
                # email through, an application generated for one
                # candidate could end up queued/sent under the admin's or
                # some other unrelated consultant's identity with no
                # error at any point. A missing consultant_id here means
                # the request itself is incomplete — surface that plainly
                # instead of guessing who to send as.
                raise HTTPException(
                    status_code=400,
                    detail="consultant_id is required to send this email.",
                )
    elif current_user.role == "RECRUITER":
        # Recruiter: same logic — try to resolve or fallback
        if body.consultant_id:
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.id == body.consultant_id,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if not consultant:
                raise HTTPException(status_code=404, detail="Consultant not found.")
            consultant_id = consultant.id
        else:
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.email == current_user.email,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if consultant:
                consultant_id = consultant.id
            else:
                # Same fix as the ADMIN branch above — no more picking an
                # arbitrary active consultant when consultant_id is missing.
                raise HTTPException(
                    status_code=400,
                    detail="consultant_id is required to send this email.",
                )
    else:
        # Consultant: resolve from logged-in user
        cons_result = await db.execute(
            sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                Consultant.user_id == current_user.id,
                # SE-8: BENCH and ON_PROJECT too. They used to miss this
                # lookup and fall back to the consultant_id in the request.
                Consultant.status != "INACTIVE",
                User.is_authorized == True
            )
        )
        consultant = cons_result.scalars().first()
        if not consultant:
            raise HTTPException(status_code=400, detail="Consultant profile not found.")
        consultant_id = consultant.id

    # SE-9: a private requirement can only be used by those who may see it,
    # and only while this consultant can still apply to it.
    from permission_service import assert_can_apply_to
    await assert_can_apply_to(db, current_user, body.requirement_id, consultant_id)

    # An application can only be sent for a candidate whose profile is 100%
    # complete. Admin/recruiter sends are always on a candidate's behalf; a
    # consultant's own plain (non-requirement) emails are not applications.
    if consultant is not None and (body.requirement_id or current_user.role in ("ADMIN", "RECRUITER")):
        _pc = await _profile_block(db, consultant)
        if _pc is not None:
            from phase3 import profile_incomplete_message
            await _notify_profile_incomplete(db, consultant, current_user, _pc[0], _pc[1])
            raise HTTPException(
                status_code=409,
                detail=profile_incomplete_message(consultant.full_name, _pc[0], _pc[1]),
            )

    # An application is sent from the candidate's own Gmail, so it cannot be
    # queued while that Gmail is disconnected (same rule as send-now below).
    # Tell the candidate, the sender and the assigned recruiter, and stop with a
    # clear message instead of queueing an email that is bound to fail.
    if consultant is not None and _gmail_not_connected(consultant):
        await _notify_gmail_not_connected(db, consultant, current_user, body.requirement_id)
        raise HTTPException(
            status_code=409,
            detail=f"Gmail not connected for {consultant.full_name or 'this candidate'}. Ask them to connect Gmail, then send again.",
        )

    # BUG FIX ("a from address not tied to any real user/consultant row
    # is being used as the sender"): body.from_email was trusted directly
    # from the request payload with no server-side verification at all —
    # the frontend's From field is read-only, but the backend had no
    # defense if that value were ever wrong, stale, or bypassed some
    # other way.
    # TIGHTENED further ("application for Ram Babu sent under a different
    # person's from-address"): this used to always allow current_user's
    # own email through as valid, even when a specific consultant had
    # just been resolved for this exact send — so a request meant to go
    # out as the resolved consultant could still slip through carrying
    # the admin/recruiter's own email as from_email with no error. Once a
    # consultant is resolved, THEIR email is the only legitimate sender —
    # the current user's own email is only accepted when no consultant
    # context exists at all (e.g. a consultant sending for themselves).
    if consultant and consultant.email:
        valid_from_emails = {consultant.email.strip().lower()}
    else:
        valid_from_emails = {(current_user.email or "").strip().lower()}
    if (body.from_email or "").strip().lower() not in valid_from_emails:
        raise HTTPException(
            status_code=400,
            detail="from_email does not match the current user or the resolved consultant — refusing to send.",
        )

    final_cc = current_user.email

    # Resolve the consultant's handling recruiter once — reused below for
    # both the CONSULTANT self-apply case (swap the self-CC for the
    # recruiter, since CC'ing yourself on your own sent mail is a no-op)
    # and the ADMIN-applies-on-behalf case (add the recruiter alongside
    # the admin). Same resolution used for the signature's Employer
    # Details block, so both agree on who "the recruiter" is.
    recruiter_email = None
    if consultant_id and consultant:
        from permission_service import get_handling_recruiter
        handling = await get_handling_recruiter(db, consultant)
        recruiter_email = handling.get("employer_email") if handling else None

    is_self_apply = final_cc.strip() == body.from_email.strip()

    if is_self_apply and recruiter_email:
        # CONSULTANT applying for themselves — CC their recruiter.
        final_cc = recruiter_email
    elif (
        current_user.role == "ADMIN"
        and recruiter_email
        and recruiter_email.strip().lower() not in final_cc.strip().lower()
    ):
        # ADMIN applying on the consultant's behalf CCs the admin AND the
        # consultant's assigned recruiter. A RECRUITER sending CCs only
        # themselves (the sending recruiter); a CONSULTANT CCs their
        # assigned recruiter (self-apply branch above).
        final_cc = f"{final_cc},{recruiter_email}"
    # RECRUITER applying on behalf: final_cc already equals the
    # recruiter's own email (current_user.email, set by default above) —
    # no extra branch needed here.

    # Per-consultant duplicate check (requirement_id + consultant_id).
    await _assert_not_already_applied(
        db, body.requirement_id, consultant_id, getattr(consultant, "full_name", None)
    )

    # Optional CC override — ADMIN / RECRUITER only. CONSULTANT sends keep
    # the automatic CC (their assigned recruiter) and any client-sent
    # cc_email is ignored. cc_email omitted (None) keeps the auto CC above.
    if body.cc_email is not None and current_user.role in ("ADMIN", "RECRUITER"):
        final_cc = _normalize_cc(body.cc_email, [body.from_email, body.to_email])

    scheduled_at = await calculate_next_scheduled_at(db, body.from_email)

    # Auto-append the sender's signature — custom (from Email Signature
    # settings) if saved, else the default computed contact-card
    # signature — same logic send_email_now uses below. This endpoint
    # (create_email_queue, used by the Compose pages) previously stored
    # body.content completely raw with no signature of any kind ever
    # appended, so a saved custom signature never showed up on emails
    # queued from Compose, only on emails sent via the Apply-to-
    # Requirement flow's send_email_now.
    final_content = body.content or ""
    final_html_content = None
    try:
        from email_template import build_signature_text, build_signature_html, resolve_sender_fields
        from permission_service import get_handling_recruiter
        sender = resolve_sender_fields(current_user, consultant)

        # Employer Details — the recruiter actually handling this
        # consultant, shown as a second block below the consultant's own
        # signature regardless of who is sending. Omitted entirely (empty
        # dict) when the consultant has no assigned recruiter either way.
        from permission_service import resolve_cc_employers
        employer_cards = await resolve_cc_employers(db, final_cc, current_user, consultant)
        employer = employer_cards[0] if employer_cards else {}
        extra_employers = employer_cards[1:]

        # Custom signature editor/save removed — always use the default
        # signature card built from the consultant's own profile details
        # (name, title, email, phone, extension, LinkedIn), plus the
        # handling recruiter's Employer Details block.
        signature = build_signature_text(
            sender["sender_name"],
            sender["sender_title"],
            sender["sender_email"],
            sender["sender_direct_number"],
            sender["sender_extension"],
            sender["sender_linkedin_url"],
            employer_name=employer.get("employer_name"),
            employer_title=employer.get("employer_title"),
            employer_email=employer.get("employer_email"),
            employer_phone=employer.get("employer_phone"),
            employer_extension=employer.get("employer_extension"),
            employer_telephone=employer.get("employer_telephone"),
            extra_employers=extra_employers,
        )
        signature_html = build_signature_html(
            sender["sender_name"],
            sender["sender_title"],
            sender["sender_email"],
            sender["sender_direct_number"],
            sender["sender_extension"],
            sender["sender_linkedin_url"],
            employer_name=employer.get("employer_name"),
            employer_title=employer.get("employer_title"),
            employer_email=employer.get("employer_email"),
            employer_phone=employer.get("employer_phone"),
            employer_extension=employer.get("employer_extension"),
            employer_telephone=employer.get("employer_telephone"),
            employer_linkedin_url=employer.get("employer_linkedin_url"),
            extra_employers=extra_employers,
        )

        final_content = f"{body.content.rstrip()}\n\n{signature.strip()}" if (body.content or "").strip() else signature.strip()

        import html as _html
        intro_html = _html.escape(body.content or "").replace("\n", "<br>")
        final_html_content = (
            f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1e293b;">{intro_html}</div>'
            + signature_html
        )
    except Exception as sig_err:
        print(f"[email_queue] signature build failed, sending without one: {sig_err}")
        traceback.print_exc()
        final_content = body.content or ""
        final_html_content = None

    item = EmailQueue(
        consultant_id=consultant_id,
        requirement_id=body.requirement_id,
        from_email=body.from_email,
        to_email=body.to_email,
        cc_email=final_cc,
        subject=body.subject,
        content=final_content,
        html_content=final_html_content,
        attachments=body.attachments,
        # NOTE: must stay QUEUED (not PROCESSING) — this item is picked up
        # later by the background worker loop (main.py's
        # _email_queue_worker_loop), which only selects/claims rows where
        # status == "QUEUED". Marking it PROCESSING here pre-empts that
        # claim query entirely, so the worker never sees it, never sends
        # it, and it sits stuck until the next server restart (the only
        # thing that resets stray PROCESSING rows back to QUEUED). The
        # "claim immediately" PROCESSING approach belongs to send_email_now,
        # which sends the item itself right away — not to this
        # queue-and-wait endpoint.
        status="QUEUED",
        sent_by_user_id=current_user.id,
        scheduled_at=scheduled_at,
    )
    await add_open_email(db, item)
    # BUG FIX: the Apply button on the dashboard and "My Applications" both
    # only update once the ACTUAL send happens — a background worker run
    # up to 60s+ later. Until then the button kept showing "Apply Now"
    # again, letting a consultant queue a second email for the same
    # requirement before the first one even sent. Mark this as applied
    # the moment it's queued instead; the worker loop below updates this
    # same Application row to SENT/FAILED once it actually goes out.
    if body.requirement_id:
        from models import Application, RequirementConsultantMatch
        existing_app_result = await db.execute(
            select(Application).where(
                Application.consultant_id == consultant_id,
                Application.requirement_id == body.requirement_id,
            )
        )
        existing_app = existing_app_result.scalars().first()
        recruiter_id = current_user.id if current_user.role in ("RECRUITER", "ADMIN") else None
        if existing_app:
            existing_app.status = "PENDING"
            existing_app.vendor_email = body.to_email
            existing_app.cc_email = final_cc
            existing_app.email_subject = body.subject
            if recruiter_id and not existing_app.recruiter_id:
                existing_app.recruiter_id = recruiter_id
        else:
            from datetime import datetime, timezone
            db.add(Application(
                consultant_id=consultant_id,
                requirement_id=body.requirement_id,
                recruiter_id=recruiter_id,
                status="PENDING",
                vendor_email=body.to_email,
                cc_email=final_cc,
                email_subject=body.subject,
                applied_at=datetime.now(timezone.utc),
            ))
        match_result = await db.execute(
            select(RequirementConsultantMatch).where(
                RequirementConsultantMatch.requirement_id == body.requirement_id,
                RequirementConsultantMatch.consultant_id == consultant_id,
            )
        )
        match = match_result.scalars().first()
        if match:
            match.status = "APPLIED"
    await db.commit()
    await db.refresh(item)
    return {
        "success": True,
        "id": str(item.id),
        "status": item.status,
        "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
    }


@router.get("/api/consultant/email-queue")
async def list_email_queue(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    consultant_id: Optional[str] = Query(None, description="Comma-separated consultant profile ids to filter by"),
    sent_by_role: Optional[str] = Query(None, description="Comma-separated roles to filter by: ADMIN, RECRUITER, CONSULTANT"),
    search: Optional[str] = Query(None, description="Free-text match against subject, to/from email, and consultant name"),
    status: Optional[str] = Query(None, description="QUEUED, PROCESSING, SENT, or FAILED — filters this consultant's own queue view"),
    light: bool = Query(False, description="Return a short content_preview instead of the full email content"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all emails in queue."""
    from models import EmailQueue, Consultant, RecruiterConsultant

    # light: the list page polls this, so read only the start of each email
    # from the database; GET /email-queue/{id} returns the full text.
    if light:
        from sqlalchemy.orm import defer
        query = select(
            EmailQueue, Consultant, User,
            func.substr(EmailQueue.content, 1, CONTENT_PREVIEW_CHARS),
            func.length(EmailQueue.content) > CONTENT_PREVIEW_CHARS,
        ).options(defer(EmailQueue.content))
    else:
        query = select(EmailQueue, Consultant, User)
    query = (
        query
        .outerjoin(Consultant, Consultant.id == EmailQueue.consultant_id)
        .outerjoin(User, User.id == EmailQueue.sent_by_user_id)
    )
    count_query = select(func.count()).select_from(EmailQueue)

    if current_user.role == "CONSULTANT":
        result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        consultant = result.scalars().first()
        if not consultant:
            return {"data": [], "total": 0, "page": page, "page_size": page_size, "pages": 1}
        query = query.where(EmailQueue.consultant_id == consultant.id)
        count_query = count_query.where(EmailQueue.consultant_id == consultant.id)
    elif current_user.role == "RECRUITER":
        # BUG FIX: recruiters saw every consultant's queue items, not just
        # their own assigned ones -- same scoping gap already fixed on the
        # Applications tracker and Pending Matches. Admin still sees all.
        assigned_result = await db.execute(
            select(RecruiterConsultant.consultant_id).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.is_active == True,
            )
        )
        assigned_ids = [row[0] for row in assigned_result.all()]
        query = query.where(EmailQueue.consultant_id.in_(assigned_ids))
        count_query = count_query.where(EmailQueue.consultant_id.in_(assigned_ids))
    elif current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    # Optional filters — "Filter by Consultant" and "Filter by Sent By Role"
    # dropdowns on the Global Email Queue screen (admin/recruiter views only;
    # a single consultant's own view has nothing meaningful to filter by).
    # For recruiters this narrows further within the assigned_ids scoping
    # already applied above (the two .where() clauses AND together), so a
    # recruiter can never widen their view to a consultant outside their
    # own roster just by passing an arbitrary consultant_id.
    if consultant_id:
        try:
            ids = [int(cid) for cid in consultant_id.split(",") if cid.strip()]
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid consultant_id filter")
        if ids:
            query = query.where(EmailQueue.consultant_id.in_(ids))
            count_query = count_query.where(EmailQueue.consultant_id.in_(ids))

    # NOTE: de-duplicated — this block was accidentally duplicated
    # verbatim (copy-paste) in an earlier revision, which was harmless
    # (the second application of the same .where() clause is a no-op)
    # but confusing and worth cleaning up.
    if status:
        valid_statuses = {"QUEUED", "PROCESSING", "SENDING", "SENT", "FAILED"}
        status_upper = status.strip().upper()
        if status_upper not in valid_statuses:
            raise HTTPException(status_code=422, detail=f"status must be one of {sorted(valid_statuses)}")
        query = query.where(EmailQueue.status == status_upper)
        count_query = count_query.where(EmailQueue.status == status_upper)

    if sent_by_role:
        roles = [r.strip().upper() for r in sent_by_role.split(",") if r.strip()]
        valid_roles = {"ADMIN", "RECRUITER", "CONSULTANT"}
        invalid = [r for r in roles if r not in valid_roles]
        if invalid:
            raise HTTPException(status_code=422, detail=f"Invalid sent_by_role values: {invalid}")
        if roles:
            query = query.where(EmailQueue.sent_by_user_id.in_(
                select(User.id).where(User.role.in_(roles))
            ))
            count_query = count_query.where(EmailQueue.sent_by_user_id.in_(
                select(User.id).where(User.role.in_(roles))
            ))

    if search:
        term = f"%{search.strip()}%"
        search_clause = or_(
            EmailQueue.subject.ilike(term),
            EmailQueue.to_email.ilike(term),
            EmailQueue.from_email.ilike(term),
            EmailQueue.consultant_id.in_(
                select(Consultant.id).where(Consultant.full_name.ilike(term))
            ),
        )
        query = query.where(search_clause)
        count_query = count_query.where(search_clause)

    # BUG FIX: page/page_size were accepted by the frontend
    # (fetchEmailQueueItems always sent them) but silently ignored here —
    # every request returned the entire table regardless of page, and the
    # response had no `page`/`page_size`/`total_pages` fields at all, so
    # AdminEmailQueueListPage's `data?.pages ?? 1` always fell back to 1.
    # Next/Prev controls looked like they worked but always showed the
    # same full list. Now actually paginated server-side.
    total = (await db.execute(count_query)).scalar_one()

    result = await db.execute(
        query.order_by(EmailQueue.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = result.all()
    from permission_service import open_application_pairs
    open_pairs = await open_application_pairs(db, [
        (item.requirement_id, item.consultant_id) for item, *_ in rows if item.status == "FAILED"
    ])
    return {
        "data": [
            {
                "id": str(item.id),
                "consultant_id": str(item.consultant_id) if item.consultant_id is not None else None,
                "consultant_name": cons.full_name if cons else (str(item.consultant_id) if item.consultant_id is not None else None),
                # Email Queue -> consultant name opens User Management (/admin/users/:userId).
                "consultant_user_id": str(cons.user_id) if cons and cons.user_id else None,
                "requirement_id": str(item.requirement_id) if item.requirement_id else None,
                "from_email": item.from_email,
                "to_email": item.to_email,
                "cc_email": item.cc_email,
                "subject": item.subject,
                **(
                    {"content": None, "content_preview": extra[0], "content_truncated": bool(extra[1])}
                    if light else {"content": item.content}
                ),
                "attachments": item.attachments,
                "status": item.status,
                "status_message": item.status_text,
                # False once the time to apply has passed: a failed send can't be retried.
                "retry_open": item.status != "FAILED" or (item.requirement_id, item.consultant_id) in open_pairs,
                "sent_by_name": sender.full_name if sender else None,
                "sent_by_role": sender.role if sender else None,
                "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
                "created_at": item.created_at.isoformat() if item.created_at else None,
                "updated_at": item.updated_at.isoformat() if item.updated_at else None,
            }
            for item, cons, sender, *extra in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": math.ceil(total / page_size) if total else 1,
    }


@router.get("/api/consultant/email-queue/signature-employer")
async def get_signature_employer(
    consultant_id: Optional[int] = Query(None),
    cc: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Employer Details cards for the Apply screen's signature preview — the
    same ones the sent email gets: one per admin/recruiter in the CC. Pass
    ?cc= (comma list) to preview an edited CC; otherwise the default CC for
    the caller's role is used (admin -> admin + assigned recruiter,
    recruiter -> themselves, consultant -> assigned recruiter)."""
    from models import Consultant
    from permission_service import resolve_cc_employers, default_cc_for_sender

    cons = None
    if current_user.role == "CONSULTANT":
        cons = (await db.execute(
            select(Consultant).where(Consultant.user_id == current_user.id)
        )).scalars().first()
    elif consultant_id:
        cons = (await db.execute(
            select(Consultant).where(Consultant.id == consultant_id)
        )).scalars().first()
    cc_list = cc if (cc is not None and current_user.role in ("ADMIN", "RECRUITER")) \
        else await default_cc_for_sender(db, current_user, cons)
    cards = await resolve_cc_employers(db, cc_list, current_user, cons)
    return {"employers": cards, "employer": cards[0] if cards else None}


@router.get("/api/consultant/email-queue/cc-options")
async def get_cc_options(
    consultant_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CC suggestions for the Apply / Compose screens. ADMIN and RECRUITER only."""
    if current_user.role not in ("ADMIN", "RECRUITER"):
        raise HTTPException(status_code=403, detail="CC options are only available to recruiters and admins.")

    from models import Consultant, RecruiterConsultant
    from permission_service import get_handling_recruiter, resolve_employer_details

    me = (current_user.email or "").strip().lower()

    def row(u, tag):
        return {"user_id": u.id, "name": u.full_name, "email": u.email, "tag": tag}

    assigned, handling_email, cons = [], None, None
    if consultant_id:
        r = await db.execute(
            select(User)
            .join(RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id)
            .where(
                RecruiterConsultant.consultant_id == consultant_id,
                RecruiterConsultant.is_active == True,
                User.is_authorized == True,
            )
        )
        assigned = r.scalars().all()
        cons = (await db.execute(select(Consultant).where(Consultant.id == consultant_id))).scalars().first()
        if cons:
            handling = await get_handling_recruiter(db, cons)
            handling_email = (handling or {}).get("employer_email") or None

    assigned_ids = {u.id for u in assigned}
    r = await db.execute(select(User).where(User.role == "RECRUITER", User.is_authorized == True))
    other_recruiters = [u for u in r.scalars().all() if u.id not in assigned_ids]

    def keep(users):
        return [u for u in users if (u.email or "").strip().lower() != me]

    groups = [
        {"title": "Assigned recruiters", "items": [row(u, "assigned") for u in keep(assigned)]},
        {"title": "Other recruiters", "items": [row(u, "recruiter") for u in keep(other_recruiters)]},
    ]

    default_selected = [current_user.email]
    if current_user.role == "ADMIN" and handling_email and handling_email.strip().lower() != me:
        default_selected.append(handling_email)

    # Employer Details card that goes in the signature (recruiter sending ->
    # themselves; admin -> the consultant's assigned recruiter).
    employer = await resolve_employer_details(db, current_user, cons)

    return {
        "sender": {"name": current_user.full_name, "email": current_user.email},
        "employer": employer,
        "default_selected": default_selected,
        "groups": [g for g in groups if g["items"]],
    }


SERVICE_ACCOUNT_DOMAINS = tuple(
    d.strip().lower().lstrip("@")
    for d in os.getenv("SERVICE_ACCOUNT_DOMAINS", "").split(",")
    if d.strip()
)


def is_service_account_email(email: Optional[str]) -> bool:
    """True when the email belongs to a configured Workspace service-account domain."""
    addr = (email or "").strip().lower()
    if "@" not in addr or not SERVICE_ACCOUNT_DOMAINS:
        return False
    return addr.split("@", 1)[1] in SERVICE_ACCOUNT_DOMAINS


def _gmail_not_connected(consultant) -> bool:
    """True when this consultant's applications cannot be sent because their
    Gmail is not connected. Service-account-domain addresses send through the
    service account and never need a personal Gmail connection."""
    if is_service_account_email(consultant.email):
        return False
    return not bool(consultant.gmail_connected)


async def _notify_gmail_not_connected(db, consultant, sender, requirement_id=None, notify_consultant: bool = True) -> None:
    """In-app alerts for a blocked send: the candidate (to connect Gmail) and
    the sender (why it was not sent). Never raises."""
    try:
        from notification_helper import notify_users
        name = consultant.full_name or "the candidate"
        if notify_consultant and consultant.user_id and consultant.user_id != sender.id:
            await notify_users(
                db, [consultant.user_id], "Connect your Gmail",
                f"{sender.full_name or 'A recruiter'} tried to apply for you, but your Gmail is not connected. "
                "Connect it so applications can be sent.",
                consultant_id=consultant.id,
            )
        await notify_users(
            db, [sender.id], "Gmail not connected",
            f"{name}'s application was not sent because Gmail is not connected.",
            consultant_id=consultant.id,
        )
        # The recruiter(s) this candidate is assigned to hear about it too, by
        # name (not the sender - they just got the notice above).
        from notification_helper import notify_assigned_recruiters_gmail_disconnected
        await notify_assigned_recruiters_gmail_disconnected(db, consultant, exclude_user_ids={sender.id})
    except Exception as e:
        print(f"[email_queue] gmail-not-connected notice failed: {e}")


async def _profile_block(db, consultant):
    """(percent, missing) when this candidate's profile is below 100%, else None.
    Never blocks a send because the check itself failed."""
    try:
        from phase3 import consultant_profile_completeness, PROFILE_COMPLETE_MIN_PCT
        pct, missing = await consultant_profile_completeness(db, consultant)
        return (pct, missing) if pct < PROFILE_COMPLETE_MIN_PCT else None
    except Exception as e:
        print(f"[email_queue] profile completeness check failed: {e}")
        return None


async def _notify_profile_incomplete(db, consultant, sender, pct, missing) -> None:
    """In-app alerts for an application blocked by an incomplete profile: the
    candidate (to finish it) and the sender (why it was not sent). Never raises."""
    try:
        from notification_helper import notify_users
        name = consultant.full_name or "the candidate"
        miss = ", ".join(missing)
        if consultant.user_id and consultant.user_id != sender.id:
            await notify_users(
                db, [consultant.user_id], "Profile incomplete - applications blocked",
                f"{sender.full_name or 'A recruiter'} tried to apply for you, but your profile is {pct}% complete. "
                f"Missing: {miss}. Complete it to 100% so applications can be sent.",
                consultant_id=consultant.id,
            )
        await notify_users(
            db, [sender.id], "Application not sent - profile incomplete",
            f"{name}'s application was not sent: profile is {pct}% complete (missing: {miss}).",
            consultant_id=consultant.id,
        )
    except Exception as e:
        print(f"[email_queue] profile-incomplete notice failed: {e}")


class NotifyGmailConnectRequest(BaseModel):
    consultant_id: int


@router.post("/api/consultant/email-queue/notify-gmail-connect")
async def notify_gmail_connect(
    body: NotifyGmailConnectRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Admin/recruiter asks a candidate to connect Gmail (Apply page button)."""
    if current_user.role not in ("ADMIN", "RECRUITER"):
        raise HTTPException(status_code=403, detail="Not allowed.")
    from models import Consultant
    consultant = (await db.execute(
        select(Consultant).where(Consultant.id == body.consultant_id)
    )).scalars().first()
    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant not found.")
    if consultant.user_id:
        from notification_helper import notify_users
        await notify_users(
            db, [consultant.user_id], "Connect your Gmail",
            f"{current_user.full_name or 'A recruiter'} asked you to connect your Gmail so applications can be sent for you.",
            consultant_id=consultant.id,
        )
    return {"success": True}


@router.post("/api/consultant/email-queue/send-now")
async def send_email_now(
    body: EmailQueueCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Enqueue an application email (`status="QUEUED"`) with rate-limited
    `scheduled_at` spacing and record a `PENDING` row in `applications`
    (plus `APPLIED` on `RequirementConsultantMatch`) — used by the
    Apply-to-Requirement page so instant-send spam triggers and request
    blocking are avoided while the background worker handles delivery.
    """
    if body.attachments is not None:
        body.attachments = await _check_new_attachments(db, current_user, body.attachments)  # SE-1

    from models import EmailQueue, Consultant, User
    from sqlalchemy import select as sa_select

    consultant_id = None

    if current_user.role == "ADMIN":
        if body.consultant_id:
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.id == body.consultant_id,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if not consultant:
                raise HTTPException(status_code=404, detail="Consultant not found.")
            consultant_id = consultant.id
        else:
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.email == current_user.email,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if consultant:
                consultant_id = consultant.id
            else:
                # BUG FIX ("application for Ram Babu sent out under a
                # different person's name/from-address") — same fix as
                # create_email_queue above: no more silently picking an
                # arbitrary ACTIVE consultant via an unordered `.limit(1)`
                # when consultant_id is missing. That person had nothing
                # to do with who this email was actually meant for.
                raise HTTPException(
                    status_code=400,
                    detail="consultant_id is required to send this email.",
                )
    elif current_user.role == "RECRUITER":
        if body.consultant_id:
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.id == body.consultant_id,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if not consultant:
                raise HTTPException(status_code=404, detail="Consultant not found.")
            consultant_id = consultant.id
        else:
            cons_result = await db.execute(
                sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                    Consultant.email == current_user.email,
                    Consultant.status == "ACTIVE",
                    User.is_authorized == True
                )
            )
            consultant = cons_result.scalars().first()
            if consultant:
                consultant_id = consultant.id
            else:
                # Same fix as the ADMIN branch above.
                raise HTTPException(
                    status_code=400,
                    detail="consultant_id is required to send this email.",
                )
    else:
        cons_result = await db.execute(
            sa_select(Consultant).join(User, User.id == Consultant.user_id).where(
                Consultant.user_id == current_user.id,
                # SE-8: BENCH and ON_PROJECT too. They used to miss this
                # lookup and fall back to the consultant_id in the request.
                Consultant.status != "INACTIVE",
                User.is_authorized == True
            )
        )
        consultant = cons_result.scalars().first()
        if not consultant:
            raise HTTPException(status_code=400, detail="Consultant profile not found.")
        consultant_id = consultant.id

    # SE-9: a private requirement can only be used by those who may see it,
    # and only while this consultant can still apply to it.
    from permission_service import assert_can_apply_to
    await assert_can_apply_to(db, current_user, body.requirement_id, consultant_id)

    # BUG FIX (the actual thing blocking sends): once a consultant is
    # resolved, THEIR email used to be the ONLY accepted from_email — full
    # stop. If that consultant hadn't connected Gmail yet (no OAuth token
    # on file), every application on their behalf was permanently stuck:
    # "No OAuth token found for candidate/consultant and not a Savantis
    # sender", with no way to actually get the email out until the
    # consultant went and connected Gmail themselves. An admin/recruiter
    # standing right here trying to send it for them had no path forward.
    #
    # FEATURE: for ADMIN/RECRUITER only (never for a CONSULTANT applying
    # for themselves — they should still connect their own Gmail, this
    # isn't a way around that), fall back to sending via the admin/
    # recruiter's OWN mailbox when the resolved consultant has no Gmail
    # connected. process_single_email_queue_item already sends any
    # "savantis" address through the domain-delegated service account
    # with no OAuth token required, so this fallback "just works" for any
    # admin/recruiter on a real @savantis.com account — no new sending
    # infrastructure needed.
    #
    # This is a real, visible trade-off, not a bug: the vendor will see
    # the admin/recruiter's address as the sender for this specific send,
    # not the consultant's. effective_from_email (not body.from_email) is
    # used for every downstream use of "who is actually sending this" —
    # validation, anti-spam scheduling, and the EmailQueue row itself —
    # so the record accurately reflects who really sent it.
    # fallback_sender_used logic removed per user request: from should ALWAYS be the applicant email address.
    effective_from_email = body.from_email

    # An application can only be sent for a candidate whose profile is 100%
    # complete. Admin/recruiter sends are always on a candidate's behalf; a
    # consultant's own plain (non-requirement) emails are not applications.
    if consultant is not None and (body.requirement_id or current_user.role in ("ADMIN", "RECRUITER")):
        _pc = await _profile_block(db, consultant)
        if _pc is not None:
            from phase3 import profile_incomplete_message
            await _notify_profile_incomplete(db, consultant, current_user, _pc[0], _pc[1])
            raise HTTPException(
                status_code=409,
                detail=profile_incomplete_message(consultant.full_name, _pc[0], _pc[1]),
            )

    # An application is sent from the candidate's own Gmail, so it cannot go
    # out while that Gmail is not connected. Tell the candidate and the sender,
    # and stop with a clear message instead of queueing a send that will fail.
    if consultant is not None and _gmail_not_connected(consultant):
        await _notify_gmail_not_connected(db, consultant, current_user, body.requirement_id)
        raise HTTPException(
            status_code=409,
            detail=f"Gmail not connected for {consultant.full_name or 'this candidate'}. Ask them to connect Gmail, then send again.",
        )

    # An application needs the candidate's resume attached.
    if body.requirement_id and not [a for a in (body.attachments or []) if a]:
        raise HTTPException(status_code=400, detail="Attach a resume to send this application.")

    # BUG FIX ("a from address not tied to any real user/consultant row
    # is being used as the sender"): body.from_email was trusted directly
    # from the request payload with no server-side verification at all —
    # the frontend's From field is read-only, but the backend had no
    # defense if that value were ever wrong, stale, or bypassed some
    # other way.
    # TIGHTENED further ("application for Ram Babu sent under a different
    # person's from-address"): this used to always allow current_user's
    # own email through as valid, even when a specific consultant had
    # just been resolved for this exact send — so a request meant to go
    # out as the resolved consultant could still slip through carrying
    # the admin/recruiter's own email as from_email with no error. Once a
    # consultant is resolved, THEIR email is the only legitimate sender —
    # the current user's own email is only accepted when no consultant
    # context exists at all (e.g. a consultant sending for themselves).
    if consultant and consultant.email:
        valid_from_emails = {consultant.email.strip().lower()}
    else:
        valid_from_emails = {(current_user.email or "").strip().lower()}
    if effective_from_email.strip().lower() not in valid_from_emails:
        raise HTTPException(
            status_code=400,
            detail="from_email does not match the current user or the resolved consultant — refusing to send.",
        )

    # CC input is honoured for ADMIN / RECRUITER only; a CONSULTANT's
    # cc_email is ignored so their assigned recruiter is always CC'd below.
    _cc_in = body.cc_email if current_user.role in ("ADMIN", "RECRUITER") else None
    final_cc = _cc_in.strip() if _cc_in else ""
    if final_cc:
        if current_user.email not in final_cc:
            final_cc = f"{final_cc},{current_user.email}"
    else:
        final_cc = current_user.email

    # Resolve the consultant's handling recruiter once — reused below for
    # both the CONSULTANT self-apply case (swap the self-CC for the
    # recruiter, since CC'ing yourself on your own sent mail is a no-op)
    # and the ADMIN-applies-on-behalf case (add the recruiter alongside
    # the admin). Same resolution used for the signature's Employer
    # Details block, so both agree on who "the recruiter" is.
    recruiter_email = None
    if consultant_id and consultant:
        from permission_service import get_handling_recruiter
        handling = await get_handling_recruiter(db, consultant)
        recruiter_email = handling.get("employer_email") if handling else None

    is_self_apply = final_cc.strip() == effective_from_email.strip()

    if is_self_apply and recruiter_email:
        # CONSULTANT applying for themselves — CC their recruiter.
        final_cc = recruiter_email
    elif (
        current_user.role == "ADMIN"
        and recruiter_email
        and recruiter_email.strip().lower() not in final_cc.strip().lower()
    ):
        # ADMIN applying on the consultant's behalf CCs the admin AND the
        # consultant's assigned recruiter. A RECRUITER sending CCs only
        # themselves (the sending recruiter); a CONSULTANT CCs their
        # assigned recruiter (self-apply branch above).
        final_cc = f"{final_cc},{recruiter_email}"
    # RECRUITER applying on behalf: final_cc already equals the
    # recruiter's own email (current_user.email, set by default above) —
    # no extra branch needed here.

    # Per-consultant duplicate check (requirement_id + consultant_id).
    await _assert_not_already_applied(
        db, body.requirement_id, consultant_id, getattr(consultant, "full_name", None)
    )

    # Optional CC override — ADMIN / RECRUITER only (see create path).
    if body.cc_email is not None and current_user.role in ("ADMIN", "RECRUITER"):
        final_cc = _normalize_cc(body.cc_email, [effective_from_email, body.to_email])

    # Auto-append the sender's contact-card signature (name, title/
    # designation, LinkedIn, email/mobile/office-extension, address) after
    # whatever the admin/recruiter/consultant typed — same sender identity
    # logic phase7.py's older preview/confirm-send endpoints use, shared
    # via email_template.resolve_sender_fields. This is the ACTUAL signature
    # that goes out on every real Apply-button send, since this endpoint
    # (not phase7.py's) is what those buttons hit.
    #
    # Also builds the matching HTML version (signature card + real company
    # banner image, embedded inline via Content-ID at send time — see
    # gmail_send_service.build_mime_message) and stores it in the new
    # html_content column, so process_single_email_queue_item can send a
    # proper multipart/alternative message later exactly as composed here,
    # without re-deriving the sender's identity at actual send time.
    #
    # BUG FIX: wrapped in try/except — any failure while building the
    # signature/HTML (e.g. models.py's new columns not migrated on this
    # database yet, or a bad field on the current_user row) used to take
    # the whole send down with it, surfacing as this endpoint's generic
    # 502 with no clue that "signature building" was the actual failure
    # point. Now falls back to plain content with no signature at all
    # rather than blocking the send — sending the application is more
    # important than the signature being present.
    final_content = body.content or ""
    final_html_content = None
    try:
        from email_template import build_signature_text, build_signature_html, resolve_sender_fields
        from permission_service import get_handling_recruiter
        sender = resolve_sender_fields(current_user, consultant)

        # Employer Details — the recruiter actually handling this
        # consultant, shown as a second block below the consultant's own
        # signature regardless of who is sending. Omitted entirely (empty
        # dict) when the consultant has no assigned recruiter either way.
        from permission_service import resolve_cc_employers
        employer_cards = await resolve_cc_employers(db, final_cc, current_user, consultant)
        employer = employer_cards[0] if employer_cards else {}
        extra_employers = employer_cards[1:]

        # Custom signature editor/save removed — always use the default
        # signature card built from the consultant's own profile details
        # (name, title, email, phone, extension, LinkedIn), plus the
        # handling recruiter's Employer Details block.
        signature = build_signature_text(
            sender["sender_name"],
            sender["sender_title"],
            sender["sender_email"],
            sender["sender_direct_number"],
            sender["sender_extension"],
            sender["sender_linkedin_url"],
            employer_name=employer.get("employer_name"),
            employer_title=employer.get("employer_title"),
            employer_email=employer.get("employer_email"),
            employer_phone=employer.get("employer_phone"),
            employer_extension=employer.get("employer_extension"),
            employer_telephone=employer.get("employer_telephone"),
            extra_employers=extra_employers,
        )
        signature_html = build_signature_html(
            sender["sender_name"],
            sender["sender_title"],
            sender["sender_email"],
            sender["sender_direct_number"],
            sender["sender_extension"],
            sender["sender_linkedin_url"],
            employer_name=employer.get("employer_name"),
            employer_title=employer.get("employer_title"),
            employer_email=employer.get("employer_email"),
            employer_phone=employer.get("employer_phone"),
            employer_extension=employer.get("employer_extension"),
            employer_telephone=employer.get("employer_telephone"),
            employer_linkedin_url=employer.get("employer_linkedin_url"),
            extra_employers=extra_employers,
        )

        final_content = f"{body.content.rstrip()}\n\n{signature.strip()}" if (body.content or "").strip() else signature.strip()

        import html as _html
        intro_html = _html.escape(body.content or "").replace("\n", "<br>")
        final_html_content = (
            f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1e293b;">{intro_html}</div>'
            + signature_html
        )
    except Exception as sig_err:
        print(f"[email_queue] signature build failed, sending without one: {sig_err}")
        traceback.print_exc()
        final_content = body.content or ""
        final_html_content = None

    from datetime import datetime, timezone
    scheduled_at = await calculate_next_scheduled_at(db, effective_from_email)
    now_utc = datetime.now(timezone.utc)

    item = EmailQueue(
        consultant_id=consultant_id,
        requirement_id=body.requirement_id,
        from_email=effective_from_email,
        to_email=body.to_email,
        cc_email=final_cc,
        subject=body.subject,
        content=final_content,
        html_content=final_html_content,
        attachments=body.attachments,
        status="QUEUED",
        sent_by_user_id=current_user.id,
        scheduled_at=scheduled_at,
    )
    await add_open_email(db, item)

    if body.requirement_id:
        from models import Application, RequirementConsultantMatch
        existing_app_result = await db.execute(
            select(Application).where(
                Application.consultant_id == consultant_id,
                Application.requirement_id == body.requirement_id,
            )
        )
        existing_app = existing_app_result.scalars().first()
        recruiter_id = current_user.id if current_user.role in ("RECRUITER", "ADMIN") else None
        if existing_app:
            existing_app.status = "PENDING"
            existing_app.vendor_email = body.to_email
            existing_app.cc_email = final_cc
            existing_app.email_subject = body.subject
            if recruiter_id and not existing_app.recruiter_id:
                existing_app.recruiter_id = recruiter_id
        else:
            from datetime import datetime, timezone
            db.add(Application(
                consultant_id=consultant_id,
                requirement_id=body.requirement_id,
                recruiter_id=recruiter_id,
                status="PENDING",
                vendor_email=body.to_email,
                cc_email=final_cc,
                email_subject=body.subject,
                applied_at=datetime.now(timezone.utc),
            ))
        match_result = await db.execute(
            select(RequirementConsultantMatch).where(
                RequirementConsultantMatch.requirement_id == body.requirement_id,
                RequirementConsultantMatch.consultant_id == consultant_id,
            )
        )
        match = match_result.scalars().first()
        if match:
            match.status = "APPLIED"

    await db.commit()
    await db.refresh(item)

    return {
        "success": True,
        "id": str(item.id),
        "status": item.status,
        "scheduled_at": (item.scheduled_at or scheduled_at or now_utc).isoformat(),
        "message": "Email queued successfully.",
        # Lets the frontend show a clear "sent as you, not as the
        # consultant" notice instead of the send silently looking
        # identical to a normal consultant-sent application.
        "sent_from": effective_from_email,
        "fallback_sender_used": False,
    }

ALLOWED_ATTACHMENT_EXTENSIONS = {".pdf", ".doc", ".docx"}
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

@router.post("/api/consultant/email-queue/upload-attachment")
async def upload_attachment(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """
    Upload attachment file and return a file reference for the email queue.

    BUG FIX: this used to save ONLY to /tmp/email_attachments. That
    directory is not durable — it can be (and has been) wiped by a
    server restart or reboot in the window between a consultant
    attaching a resume and the background worker actually sending the
    queued email (up to 60s later, longer if the queue backs up). When
    the file was gone by send time, the app silently sent the email
    with no attachment and marked it "Sent successfully" with no error
    anywhere. Now the file is also uploaded to Spaces (durable,
    survives restarts) and the returned reference points there; the
    /tmp copy is kept only as a same-process fast path.
    """
    # Only PDF and Word files may be attached to queued emails.
    if os.path.splitext(file.filename or "")[1].lower() not in ALLOWED_ATTACHMENT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="File type not allowed. Only PDF, DOC and DOCX files can be attached.",
        )
    safe_original = sanitize_attachment_filename(file.filename)
    unique_name = f"u{current_user.id}_{uuid.uuid4()}__{safe_original}"
    contents = await file.read(MAX_ATTACHMENT_BYTES + 1)
    if len(contents) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="Attachment must be 10 MB or smaller.")

    from s3_service import upload_file_to_s3
    import io
    import asyncio

    s3_key = f"{EMAIL_ATTACHMENT_S3_PREFIX}{unique_name}"
    # PERFORMANCE: upload_file_to_s3 is a blocking/synchronous call; running
    # it directly inside this async endpoint blocks the whole event loop
    # for the duration of the upload. Offload to a worker thread instead.
    uploaded = await asyncio.to_thread(
        upload_file_to_s3, io.BytesIO(contents), s3_key, file.content_type or "application/octet-stream"
    )
    # S3-ONLY FIX: no local /tmp copy any more — Spaces is the only store.
    if not uploaded:
        raise HTTPException(status_code=502, detail="Attachment upload to storage failed. Please retry.")
    stored_reference = s3_key
    file_path = s3_key

    return {
        "success": True,
        "filename": file.filename,
        "stored_name": stored_reference,
        "path": file_path,
        "size_bytes": len(contents),
        "content_type": file.content_type,
    }


async def _assert_attachment_ref_access(
    db: AsyncSession,
    current_user: User,
    clean_ref: str,
) -> None:
    """Enforce role and ownership checks for download_queue_attachment."""
    norm = clean_ref.replace("\\", "/")
    if ".." in norm.split("/"):
        raise HTTPException(status_code=400, detail="Invalid attachment reference.")

    if "/" in norm and not (
        norm.startswith(EMAIL_ATTACHMENT_S3_PREFIX) or norm.startswith("resumes/")
    ):
        raise HTTPException(status_code=403, detail="Invalid attachment key prefix.")

    if current_user.role == "ADMIN":
        return

    # Freshly uploaded attachment by this user before EmailQueue row creation
    if norm.startswith(f"{EMAIL_ATTACHMENT_S3_PREFIX}u{current_user.id}_"):
        return

    from models import Application, Consultant, EmailQueue, GeneratedResume, RecruiterConsultant
    basename = os.path.basename(norm)

    # Determine consultant_ids accessible to this caller
    allowed_consultant_ids: set[int] = set()
    if current_user.role == "CONSULTANT":
        c_rows = (await db.execute(select(Consultant.id).where(Consultant.user_id == current_user.id))).scalars().all()
        allowed_consultant_ids.update(c_rows)
    elif current_user.role == "RECRUITER":
        rc_rows = (await db.execute(
            select(RecruiterConsultant.consultant_id).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.is_active == True,
            )
        )).scalars().all()
        allowed_consultant_ids.update(rc_rows)
    else:
        raise HTTPException(status_code=403, detail="Insufficient permissions to access attachments.")

    # 1. Check GeneratedResume ownership
    res_rows = (await db.execute(
        select(GeneratedResume.consultant_id).where(
            or_(GeneratedResume.docx_path == norm, GeneratedResume.pdf_path == norm)
        )
    )).scalars().all()
    if any(cid in allowed_consultant_ids for cid in res_rows):
        return

    # 2. Check Application ownership (attachments_sent / resume_attachment_path)
    if allowed_consultant_ids:
        app_rows = (await db.execute(
            select(Application.resume_attachment_path, Application.attachments_sent).where(
                Application.consultant_id.in_(list(allowed_consultant_ids))
            )
        )).all()
        for r_path, att_sent in app_rows:
            if r_path and (r_path == norm or os.path.basename(r_path) == basename):
                return
            if isinstance(att_sent, list) and any(
                str(a) == norm or os.path.basename(str(a)) == basename for a in att_sent
            ):
                return

    # 3. Check EmailQueue ownership (accessible items for this caller)
    eq_query = select(EmailQueue.attachments)
    if current_user.role == "CONSULTANT":
        if not allowed_consultant_ids:
            raise HTTPException(status_code=403, detail="Not authorized to access this attachment.")
        eq_query = eq_query.where(EmailQueue.consultant_id.in_(list(allowed_consultant_ids)))
    else:
        clauses = [EmailQueue.sent_by_user_id == current_user.id]
        if allowed_consultant_ids:
            clauses.append(EmailQueue.consultant_id.in_(list(allowed_consultant_ids)))
        eq_query = eq_query.where(or_(*clauses))

    eq_rows = (await db.execute(eq_query)).scalars().all()
    for atts in eq_rows:
        if isinstance(atts, list):
            for a in atts:
                ref_val = a.get("path") if isinstance(a, dict) else str(a)
                if ref_val and (ref_val == norm or os.path.basename(ref_val) == basename):
                    return

    raise HTTPException(status_code=403, detail="Not authorized to access this attachment.")


@router.get("/api/consultant/email-queue/download-attachment")
async def download_queue_attachment(
    ref: str = Query(...),
    force_stream: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get a downloadable URL or serve attachment file for email queue item.

    Serves the real attachment file as-is (DOCX stays DOCX — no
    on-demand PDF conversion). Used by EmailDetailModal,
    ApplicationEmailPreviewModal, EmailPreviewModal, and the Email Queue
    list pages.

    BUG FIX ("view directly downloads instead of previewing" for local
    attachments): this endpoint is view-only for every caller (none of
    it is a "download the original file" button), and the frontend's
    openViewableAttachment only gets an actual in-browser preview for a
    non-natively-viewable type like DOCX when it receives the
    {url, filename, mimeType} JSON wrapper — that URL is a real, publicly
    fetchable presigned link it can hand to Google's Docs Viewer, whose
    own servers fetch it (browser CORS never applies there). A local
    (non-Spaces) attachment used to skip straight to FileResponse —
    real file bytes with no external-viewer routing at all — and a
    browser has no built-in renderer for DOCX regardless of headers, so
    "viewing" one just triggered a save/open-with-Word download prompt.
    Upload the local bytes to Spaces on the fly (mirroring the same
    self-heal-by-uploading pattern used elsewhere in this codebase) so
    every attachment, local or not, gets a real presigned URL and goes
    through the same in-browser preview path.
    """
    from s3_service import generate_presigned_url, upload_file_to_s3
    import io

    clean_ref = ref.strip()
    if not clean_ref:
        raise HTTPException(status_code=400, detail="ref is required")

    await _assert_attachment_ref_access(db, current_user, clean_ref)

    import mimetypes as _mimetypes

    # In-screen resume viewer (frontend ResumeFileDrawer) asks for the real
    # file bytes with force_stream=true: the Spaces bucket has no CORS
    # policy, so the browser can't fetch a presigned URL itself. Stream the
    # bytes through this same-origin endpoint instead of returning JSON.
    if force_stream:
        from fastapi.responses import Response
        basename = os.path.basename(clean_ref)
        mime_type = _mimetypes.guess_type(basename)[0] or "application/octet-stream"
        body_bytes = None
        local_path = os.path.join(UPLOAD_DIR, basename)
        if os.path.exists(local_path):
            with open(local_path, "rb") as f:
                body_bytes = f.read()
        else:
            from s3_service import download_file_from_s3
            for key in (clean_ref, f"{EMAIL_ATTACHMENT_S3_PREFIX}{basename}"):
                body_bytes, _ = await asyncio.to_thread(download_file_from_s3, key)
                if body_bytes:
                    break
        if not body_bytes:
            raise HTTPException(status_code=404, detail="Attachment file not found.")
        return Response(
            content=body_bytes,
            media_type=mime_type,
            headers={"Content-Disposition": "inline; filename=\"%s\"" % basename.encode("ascii", "ignore").decode().replace('"', "")},
        )

    # 1. Try Spaces S3 presigned URL directly if ref is an S3 key
    if clean_ref.startswith(EMAIL_ATTACHMENT_S3_PREFIX) or clean_ref.startswith("resumes/") or "/" in clean_ref:
        url = generate_presigned_url(clean_ref)
        if url:
            basename = os.path.basename(clean_ref)
            mime_type = _mimetypes.guess_type(basename)[0] or "application/octet-stream"
            return {"url": url, "filename": basename, "mimeType": mime_type}

    # 2. Try local file path if present — upload to Spaces on the fly so
    # it gets a real presigned URL (see BUG FIX above) instead of being
    # served as raw bytes with no viewer routing.
    filename = os.path.basename(clean_ref)
    local_path = os.path.join(UPLOAD_DIR, filename)
    if os.path.exists(local_path):
        mime_type = _mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(local_path, "rb") as f:
            local_bytes = f.read()
        import hashlib
        content_tag = hashlib.sha256(local_bytes).hexdigest()[:16]
        temp_s3_key = f"{EMAIL_ATTACHMENT_S3_PREFIX}view-temp/{content_tag}/{filename}"
        uploaded = await asyncio.to_thread(upload_file_to_s3, io.BytesIO(local_bytes), temp_s3_key, mime_type)
        if uploaded:
            url = generate_presigned_url(temp_s3_key)
            if url:
                return {"url": url, "filename": filename, "mimeType": mime_type}
        # Upload failed for some reason — fall back to serving the raw
        # file directly so viewing still degrades to a download rather
        # than breaking outright.
        from fastapi.responses import FileResponse
        return FileResponse(local_path, filename=filename, media_type=mime_type)

    # 3. Try fallback with S3 prefix
    s3_key = f"{EMAIL_ATTACHMENT_S3_PREFIX}{filename}"
    url = generate_presigned_url(s3_key)
    if url:
        mime_type = _mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return {"url": url, "filename": filename, "mimeType": mime_type}

    raise HTTPException(status_code=404, detail="Attachment file not found.")


# ---------------------------------------------------------------------------
# BUG FIX (routing): these three routes take a bare numeric id
# (/{item_id}), but were previously registered ahead of literal-path
# routes like /upload-attachment, /download-attachment, and /send-now.
# Starlette matches routes by path *shape* in registration order before
# FastAPI validates each path parameter's type — with no type converter,
# "/{item_id}" matches ANY single path segment string, including
# "download-attachment". That meant GET
# /api/consultant/email-queue/download-attachment was being captured by
# get_email_queue_item first, and failed with a 422 (int conversion
# failure on "download-attachment") before ever reaching the real
# endpoint below. Fixed two ways together: the literal-path routes above
# are now registered first, and `{item_id:int}` makes the path itself
# only match numeric segments, so non-numeric literal paths never route
# here regardless of declaration order.
# ---------------------------------------------------------------------------

@router.get("/api/consultant/email-queue/{item_id:int}")
async def get_email_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get single email queue item."""
    from models import EmailQueue
    result = await db.execute(
        select(EmailQueue).where(EmailQueue.id == item_id)
    )
    item = result.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Email queue item not found")
    await _assert_email_queue_access(db, current_user, item)
    return {
        "id": str(item.id),
        "consultant_id": str(item.consultant_id),
        "requirement_id": str(item.requirement_id) if item.requirement_id else None,
        "from_email": item.from_email,
        "to_email": item.to_email,
        "subject": item.subject,
        "content": item.content,
        "attachments": item.attachments,
        "status": item.status,
        "status_message": item.status_text,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


@router.patch("/api/consultant/email-queue/{item_id:int}/status")
async def update_email_queue_status(
    item_id: int,
    body: EmailQueueStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update email queue item status."""
    from models import EmailQueue
    result = await db.execute(
        select(EmailQueue).where(EmailQueue.id == item_id)
    )
    item = result.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Email queue item not found")
    await _assert_email_queue_access(db, current_user, item)

    valid_statuses = {"QUEUED", "SENT", "FAILED"}
    if body.status not in valid_statuses:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of: {sorted(valid_statuses)}"
        )

    # BUG FIX: a consultant could PATCH their own queued email straight to
    # SENT, which made the requirement show APPLIED (and the application
    # count go up) although nothing was ever sent. SENT / FAILED are results
    # of an actual send attempt, so only the send worker (which writes them
    # directly) and admin/recruiter accounts may set them; a consultant may
    # still put an item back to QUEUED.
    if current_user.role == "CONSULTANT" and body.status in ("SENT", "FAILED"):
        raise HTTPException(
            status_code=403,
            detail="Consultants cannot set an email to SENT or FAILED; status is set automatically when the email is sent.",
        )

    # The only change a person may make is FAILED -> QUEUED, which is a retry.
    # Every other status is the result of a real send, written by the worker:
    # putting a sent email back in the queue sent it to the client twice.
    if body.status != item.status:
        if body.status != "QUEUED" or item.status != "FAILED":
            raise HTTPException(
                status_code=409,
                detail=f"An email that is {item.status} cannot be set to {body.status}. Only a failed email can be retried.",
            )
        await requeue_failed_queue_item(db, item)
    await db.commit()
    return {"success": True, "id": str(item.id), "status": item.status}


def may_already_be_sent(item) -> bool:
    return (item.status_text or "").startswith(MAY_BE_SENT_PREFIX)


async def requeue_failed_queue_item(db: AsyncSession, item, app=None) -> None:
    """
    Shared by the Email Queue retry (below) and the Applications Tracker
    replay (phase5_pkg/recruiter_routes.py retry_failed_application), so a
    retry behaves the same from both screens. Puts a FAILED queue item back
    in the send queue for the existing worker, sends its application back
    to QUEUED, and the match back to APPLIED (a failed send had put the
    match back to MATCHING; it is being applied again). Does not commit and
    does no access check: the caller does both.
    `app` may be passed when the caller already loaded the application.
    """
    from models import Application, RequirementConsultantMatch
    from permission_service import assert_open_for_application

    # 409 if already sent, or another email for it is waiting.
    await _assert_not_already_applied(db, item.requirement_id, item.consultant_id, retry=True)
    # A retry sends the application now, so it must still be allowed.
    await assert_open_for_application(db, item.requirement_id, item.consultant_id)

    from sqlalchemy.exc import IntegrityError
    try:
        async with db.begin_nested():
            item.status = "QUEUED"
            item.status_text = None
            item.scheduled_at = datetime.now(timezone.utc)
    except IntegrityError as exc:
        if OPEN_EMAIL_INDEX not in str(exc):
            raise
        raise HTTPException(status_code=409, detail="This application is already in the email queue.")

    if app is None and item.requirement_id:
        app = (await db.execute(
            select(Application).where(
                Application.consultant_id == item.consultant_id,
                Application.requirement_id == item.requirement_id,
                Application.status == "FAILED",
            )
        )).scalars().first()
    if app is not None:
        app.status = "QUEUED"
        app.error_message = None

    if not item.requirement_id:
        return

    match_row = (await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.consultant_id == item.consultant_id,
            RequirementConsultantMatch.requirement_id == item.requirement_id,
            RequirementConsultantMatch.status == "MATCHING",
        )
    )).scalars().first()
    if match_row is not None:
        match_row.status = "APPLIED"


@router.post("/api/consultant/email-queue/{item_id:int}/retry")
async def retry_failed_email_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Puts a FAILED email back in the send queue (Retry on the Email Queue
    page and in the email detail popup). The existing queue worker sends it
    again, so the normal send gap, attachments and status updates apply.
    Admin may retry any item; a recruiter those of assigned consultants or
    their own sends; a consultant only their own (same access rule as the
    other single-item endpoints).
    Mirrors the Applications Tracker replay: the linked application goes
    back to QUEUED and the match back to APPLIED, so the requirement does
    not show as applied before the mail has actually been sent.
    """
    from models import EmailQueue

    item = (await db.execute(
        select(EmailQueue).where(EmailQueue.id == item_id)
    )).scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Email queue item not found")
    await _assert_email_queue_access(db, current_user, item)

    if item.status != "FAILED":
        raise HTTPException(status_code=400, detail="Only failed emails can be retried")

    # Includes the duplicate guard: 409 if this consultant already has a SENT
    # application (or another send still queued) for the same requirement.
    await requeue_failed_queue_item(db, item)

    await db.commit()
    return {"success": True, "id": str(item.id), "status": item.status, "message": "Queued again. It will be sent shortly."}


@router.delete("/api/consultant/email-queue/{item_id:int}")
async def delete_email_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete email queue item."""
    from models import Application, EmailQueue, RequirementConsultantMatch
    # BE-8: lock the row, so the send worker cannot claim it while we delete.
    result = await db.execute(
        select(EmailQueue).where(EmailQueue.id == item_id).with_for_update(of=EmailQueue)
    )
    item = result.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Email queue item not found")
    await _assert_email_queue_access(db, current_user, item)

    # BE-8: the worker is sending this one now; deleting it would leave the
    # application out of step with what actually goes out.
    if item.status in ("PROCESSING", "SENDING"):
        raise HTTPException(
            status_code=409,
            detail="This email is being sent right now and cannot be deleted. Try again in a moment.",
        )

    if item.requirement_id and item.status != "SENT":
        other_active = (await db.execute(
            select(EmailQueue.id).where(
                EmailQueue.consultant_id == item.consultant_id,
                EmailQueue.requirement_id == item.requirement_id,
                EmailQueue.id != item.id,
                EmailQueue.status.in_((*OPEN_STATUSES, "SENT")),
            ).limit(1)
        )).scalar_one_or_none()

        if not other_active:
            app_row = (await db.execute(
                select(Application).where(
                    Application.consultant_id == item.consultant_id,
                    Application.requirement_id == item.requirement_id,
                )
            )).scalars().first()

            has_sent_app = app_row is not None and app_row.status == "SENT"
            if app_row is not None and app_row.status == "PENDING":
                await db.delete(app_row)

            if not has_sent_app:
                match_row = (await db.execute(
                    select(RequirementConsultantMatch).where(
                        RequirementConsultantMatch.requirement_id == item.requirement_id,
                        RequirementConsultantMatch.consultant_id == item.consultant_id,
                    )
                )).scalars().first()
                if match_row is not None and match_row.status == "APPLIED":
                    match_row.status = "MATCHING"

    await db.delete(item)
    await db.commit()
    return {"success": True, "message": f"Email queue item {item_id} deleted"}

UPLOAD_DIR = "/tmp/email_attachments"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Prefix so download_file_from_s3 in the send worker can tell "this is a
# Spaces key" apart from a bare local filename (legacy queue rows saved
# before this fix still have a plain filename with no prefix).
EMAIL_ATTACHMENT_S3_PREFIX = "email-queue-attachments/"

# BUG FIX: attachment refs were stored as bare "<uuid><ext>" with the
# person's original filename discarded entirely at upload time (see
# upload_attachment below) — nothing anywhere recorded it, so every screen
# that later displays or downloads the attachment (Email Preview modal,
# resume-download endpoint) had no choice but to show the meaningless
# UUID/S3-key as the "filename". New uploads now embed the sanitized
# original name in the stored key itself ("<uuid>__<original-name>"), and
# original_filename_from_ref() strips the UUID prefix back off for display.
# Refs uploaded before this change has no original name recorded anywhere
# and will still show as their raw basename — that's unrecoverable without
# re-uploading, but everything sent from here on will show correctly.
import re as _re

_ATTACHMENT_UUID_PREFIX_RE = _re.compile(
    r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}__'
)


def safe_upload_path(ref: str):
    """SE-1: the file a stored reference names inside UPLOAD_DIR, or None if
    it is absolute, uses "..", or resolves (links too) to somewhere else."""
    if not ref or "\x00" in ref or os.path.isabs(ref) or ".." in ref.replace("\\", "/").split("/"):
        return None
    base = os.path.realpath(UPLOAD_DIR)
    path = os.path.realpath(os.path.join(base, ref))
    return path if path.startswith(base + os.sep) else None


async def _check_new_attachments(db: AsyncSession, current_user: User, refs) -> list:
    """SE-1: a request may only attach uploaded files that the caller has
    access to. Server paths and other storage keys are refused."""
    checked = []
    for ref in refs or []:
        if not ref:
            continue
        name = ref[len(EMAIL_ATTACHMENT_S3_PREFIX):] if ref.startswith(EMAIL_ATTACHMENT_S3_PREFIX) else ""
        if name in ("", ".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise HTTPException(status_code=400, detail="Invalid attachment. Please upload the file again.")
        await _assert_attachment_ref_access(db, current_user, ref)
        checked.append(ref)
    return checked


def sanitize_attachment_filename(name: str) -> str:
    """Strip path components and characters unsafe in an S3 key / HTTP
    Content-Disposition header, while keeping the name human-readable."""
    name = os.path.basename(name or "").strip()
    name = _re.sub(r'[\\/:*?"<>|\r\n]', "_", name)
    return name[:150] or "attachment"


def original_filename_from_ref(ref: str) -> str:
    """Recover the human-readable filename from a stored attachment
    reference. See note above — only works for refs uploaded after this
    fix; older ones fall back to their raw basename, same as before."""
    base = os.path.basename(ref or "")
    return _ATTACHMENT_UUID_PREFIX_RE.sub("", base) or base