# phase2.py
# ---------------------------------------------------------------------------
# Phase 2 — Gmail Requirement Intake, Parser, Cleaner, Deduplication
#
# Architecture: single flat file in project root, same pattern as
# phase3.py / phase4.py. Reuses get_db, get_current_user from auth.py —
# no circular dependency with main.py.
#
# This file deliberately does NOT reimplement consultant/user/recruiter
# management endpoints — those already exist correctly in phase3.py/phase4.py.
# Only the genuinely new Phase 2 endpoints (Task 6 of the doc) live here.
#
# New endpoints:
#
#   GET   /api/requirements/{requirement_id}          single requirement detail
#   PATCH /api/requirements/{requirement_id}/status    update requirement status
#   GET   /api/requirements/stats                      dashboard summary counts
#   GET   /api/admin/gmail-emails                      list all gmail emails
#   GET   /api/admin/raw-emails/{id}                   get single raw email
#   POST  /api/admin/raw-emails/{id}/reparse           queue email for cron reparse
#   GET   /api/admin/gmail-accounts                    list all gmail accounts
#   GET   /api/admin/gmail-sync-logs                   list sync logs
#
# Note: GET /api/requirements (list, paginated, filterable) already exists
# in main.py — not duplicated here.
# ---------------------------------------------------------------------------

from __future__ import annotations

import html
import logging
import math
import time
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, case, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import User, Requirement, Email
from auth import get_current_user
from cleaner import html_to_text
from account_mode import (
    load_account_modes,
    effective_mode,
    public_or_own_clause,
    public_or_own_sql,
)
from permission_service import can_view_mailbox_item

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires role: {list(roles)}",
        )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

def _coerce_skills_list(value) -> List[str]:
    """parsed_fields['skills'] is normally a List[str], but older rows may
    hold a comma/semicolon separated string. Normalize so one odd row can't
    500 the View JD popup."""
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [x.strip() for x in re.split(r"[,;|\n]", value) if x.strip()]
    return []


def _coerce_experience(value) -> Optional[str]:
    """experience is a string in parsed_fields; tolerate numbers/lists."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        value = ", ".join(str(v).strip() for v in value if v is not None and str(v).strip())
    value = str(value).strip()
    return value or None


class RequirementDetailResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    # Linked gmail_emails row — lets the View JD popup show the original email.
    raw_email_id: Optional[str] = None
    role: str
    vendor: Optional[str] = None
    vendor_email: Optional[str] = None
    vendor_contact: Optional[str] = None
    client: Optional[str] = None
    location: Optional[str] = None
    work_mode: Optional[str] = None
    employment_types: Optional[List[str]] = None
    rate: Optional[str] = None
    duration: Optional[str] = None
    experience: Optional[str] = None
    skills: Optional[List[str]] = None
    job_description: Optional[str] = None
    parsed_fields: Optional[dict] = None
    parse_confidence: Optional[float] = None
    status: str
    received_date: Optional[str] = None
    # False once the application window has passed (permission_service).
    apply_open: bool = True
    account_email: Optional[str] = None
    mode: Optional[str] = "public"


class UpdateStatusRequest(BaseModel):
    status: str = Field(..., min_length=1)


class RequirementStatsResponse(BaseModel):
    total: int
    new: int
    reviewing: int
    submitted: int
    interviewing: int
    closed: int
    rejected: int


# ---------------------------------------------------------------------------
# Requirement detail / status / stats — Task 6
# ---------------------------------------------------------------------------

@router.get(
    "/api/requirements/stats",
    response_model=RequirementStatsResponse,
    summary="Get requirement counts by status (admin/recruiter dashboard)",
)
async def get_requirement_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")

    # Scope to current_user: RECRUITER only counts public + their own private requirements
    where_req = []
    if current_user.role == "RECRUITER":
        user_email = (current_user.email or "").lower().strip()
        _modes = await load_account_modes(db)
        where_req.append(
            public_or_own_clause(Requirement.mode, Requirement.account_email, _modes, user_email)
        )

    subq = select(
        Requirement.status,
        func.count(Requirement.id).label("c"),
    )
    if where_req:
        subq = subq.where(*where_req)
    subq = subq.group_by(Requirement.status).subquery()

    result = await db.execute(
        select(
            func.sum(text("c")).label("total"),
            func.sum(text("c")).filter(text("status = 'NEW'")).label("new"),
            func.sum(text("c")).filter(text("status = 'REVIEWING'")).label("reviewing"),
            func.sum(text("c")).filter(text("status = 'SUBMITTED'")).label("submitted"),
            func.sum(text("c")).filter(text("status = 'INTERVIEWING'")).label("interviewing"),
            func.sum(text("c")).filter(text("status = 'CLOSED'")).label("closed"),
            func.sum(text("c")).filter(text("status = 'REJECTED'")).label("rejected"),
        ).select_from(subq)
    )
    row = result.first()
    return RequirementStatsResponse(
        total=int(row.total or 0),
        new=int(row.new or 0),
        reviewing=int(row.reviewing or 0),
        submitted=int(row.submitted or 0),
        interviewing=int(row.interviewing or 0),
        closed=int(row.closed or 0),
        rejected=int(row.rejected or 0),
    )


@router.get(
    "/api/requirements/{requirement_id}",
    response_model=RequirementDetailResponse,
    summary="Get a single requirement's full detail",
)
async def get_requirement_detail(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER", "CONSULTANT")

    result = await db.execute(select(Requirement).where(Requirement.id == requirement_id))
    requirement = result.scalars().first()
    if not requirement:
        raise HTTPException(status_code=404, detail="Requirement not found")

    # Visibility checks for private requirements:
    # ADMIN: full access.
    # RECRUITER: public requirements + private requirements received on their own email.
    # CONSULTANT: public requirements + private requirements from their assigned recruiter(s) or their own email.
    req_acc = (getattr(requirement, "account_email", None) or "").lower().strip()
    # Mode is decided by the owning gmail account (single source of truth);
    # rows with no matching account keep their own stored mode.
    req_mode = effective_mode(getattr(requirement, "mode", None), req_acc, await load_account_modes(db))

    if req_mode == "private":
        if current_user.role == "RECRUITER":
            user_email = (current_user.email or "").lower().strip()
            if req_acc != user_email:
                raise HTTPException(status_code=403, detail="Not authorized to view this private requirement")
        elif current_user.role == "CONSULTANT":
            # Check if requirement matches their assigned recruiter or themselves
            user_email = (current_user.email or "").lower().strip()
            if req_acc != user_email:
                from models import Consultant, RecruiterConsultant
                cons_res = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
                cons = cons_res.scalars().first()
                if not cons:
                    raise HTTPException(status_code=403, detail="Not authorized to view this private requirement")

                # Fetch assigned recruiters
                assigned_q = (
                    select(User.email)
                    .join(RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id)
                    .where(
                        RecruiterConsultant.consultant_id == cons.id,
                        RecruiterConsultant.is_active == True,
                    )
                )
                recruiter_emails = {r[0].lower().strip() for r in (await db.execute(assigned_q)).all() if r[0]}
                if cons.sales_recruiter_user_id:
                    sr_res = await db.execute(select(User.email).where(User.id == cons.sales_recruiter_user_id))
                    sr_email = sr_res.scalar_one_or_none()
                    if sr_email:
                        recruiter_emails.add(sr_email.lower().strip())

                if req_acc not in recruiter_emails:
                    raise HTTPException(status_code=403, detail="Not authorized to view this private requirement")

    # experience/skills are NOT real columns on Requirement — they only
    # ever live inside parsed_fields (see dedup.py / reparse_email below).
    # Reading requirement.experience / requirement.skills directly would
    # raise AttributeError the moment this endpoint is hit. Pull them out
    # of parsed_fields instead.
    parsed_fields = requirement.parsed_fields or {}

    from permission_service import open_requirement_ids
    return RequirementDetailResponse(
        apply_open=bool(await open_requirement_ids(db, current_user, [requirement])),
        id=str(requirement.id),
        raw_email_id=str(requirement.raw_email_id) if requirement.raw_email_id is not None else None,
        role=requirement.role,
        vendor=requirement.vendor,
        vendor_email=requirement.vendor_email,
        vendor_contact=requirement.vendor_contact,
        client=requirement.client,
        location=requirement.location,
        work_mode=requirement.work_mode,
        employment_types=requirement.employment_types,
        rate=requirement.rate,
        duration=requirement.duration,
        experience=_coerce_experience(parsed_fields.get("experience")),
        skills=_coerce_skills_list(parsed_fields.get("skills")),
        job_description=requirement.job_description,
        parsed_fields=requirement.parsed_fields,
        parse_confidence=float(requirement.parse_confidence) if requirement.parse_confidence is not None else None,
        status=requirement.status,
        received_date=requirement.received_date.isoformat() if requirement.received_date else None,
        account_email=requirement.account_email,
        mode=req_mode,
    )


@router.patch(
    "/api/requirements/{requirement_id}/status",
    summary="Update a requirement's status (admin/recruiter only)",
)
async def update_requirement_status(
    requirement_id: int,
    payload: UpdateStatusRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")

    result = await db.execute(select(Requirement).where(Requirement.id == requirement_id))
    requirement = result.scalars().first()
    if not requirement:
        raise HTTPException(status_code=404, detail="Requirement not found")

    req_acc = (getattr(requirement, "account_email", None) or "").lower().strip()
    req_mode = effective_mode(getattr(requirement, "mode", None), req_acc, await load_account_modes(db))
    if req_mode == "private" and current_user.role == "RECRUITER":
        user_email = (current_user.email or "").lower().strip()
        if req_acc != user_email:
            raise HTTPException(status_code=403, detail="Not authorized to update this private requirement")

    if payload.status not in Requirement.VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of: {sorted(Requirement.VALID_STATUSES)}",
        )

    requirement.status = payload.status
    await db.commit()

    logger.info(
        "Requirement id=%s status changed to '%s' by user=%s",
        requirement_id, payload.status, current_user.email,
    )
    return {"success": True, "message": f"Status updated to {payload.status}"}


# ---------------------------------------------------------------------------
# Gmail Emails endpoints — reads from gmail_emails table
# All columns included as per table structure
# ---------------------------------------------------------------------------

# BUG FIX ("Raw Email Viewer shows literal HTML tags/markup" -- confirmed
# real case: a full <!DOCTYPE html>...<style>...</style>...<p>... document
# rendered verbatim in the read-only viewer instead of readable text): this
# endpoint has always returned body_text/body_html completely raw -- no
# caller-side conversion at all. That's invisible for a plain-text email
# (body_text alone is already readable), but for an HTML-templated email
# (the overwhelmingly common case for recruiter broadcasts) with no real
# body_text, callers were left to guess how to render body_html themselves.
# GmailPage.tsx's own email-detail modal already has a crude client-side
# fallback for this (a bare `.replace(/<[^>]+>/g, " ")` regex, which strips
# tags but leaves <style> block CSS sitting in the output as visible text --
# see that function's own BUG FIX history), but RawEmailModal.tsx (the
# Requirements page's "Raw Email Viewer", i.e. THIS exact symptom) has no
# fallback at all -- it renders whatever this endpoint sends completely
# verbatim inside a <pre> block. Meanwhile the Apply screen shows clean
# text because it reads the Requirement's own already-cleaned
# job_description (cleaned once, at ingestion, via
# cleaner.clean_requirement_text -- see dedup.py's save_requirement), not
# this endpoint at all -- so the two screens were never guaranteed to
# agree. Computing one correctly-converted "body" HERE, backend-side, using
# the SAME html_to_text() this file already imports (and dedup.py already
# uses for the ingestion-time cleaning that makes the Apply screen work),
# fixes it at the one source both screens should share, instead of leaving
# every caller to reinvent (or skip) its own HTML-to-text conversion.
# Purely additive to the response shape -- every existing key is
# unchanged, this only adds a new "body" key -- so it can't break any
# caller that doesn't already read it. GmailPage.tsx's own emailBody()
# already prefers e.body first when present, so it picks this up
# automatically too, upgrading its own cruder fallback for free rather
# than leaving two different, inconsistent conversions in the codebase.
#
# Defined as its own top-level function, BEFORE get_raw_email, and used
# nowhere else in its own body except its own two parameters -- kept
# fully self-contained on purpose so it can't accidentally end up nested
# inside (or swallowing) the endpoint function below it.
# Characters that render as a space (or nothing) but aren't a plain
# U+0020 -- NBSP, narrow NBSP, thin/figure spaces, zero-width space/joiners,
# word joiner, BOM. Same set as the Gmail search fix further down.
_DISPLAY_INVISIBLE_SPACES = re.compile(
    "[\u00A0\u1680\u180E\u2000-\u200D\u202F\u205F\u3000\u2060\uFEFF]"
)


def _tidy_display_text(text_value: Optional[str]) -> Optional[str]:
    """Whitespace cleanup for the read-only Raw Email Viewer ONLY.

    BUG FIX ("Raw Email Viewer shows big gaps between lines"): the
    text/plain part that mass-mailers generate from their HTML template
    turns every <p>, <br> and &nbsp; spacer paragraph into a newline, so
    each real line arrives followed by 2-6 blank or whitespace-only lines.
    _build_display_body() returned that verbatim and the viewer's
    whitespace-pre-wrap <pre> rendered every one of them.

    Keeps paragraph breaks (one blank line) rather than squashing to single
    newlines like clean_requirement_text() does, so the viewer stays
    readable. Display-only: stored body_text/body_html and parsing are
    untouched.
    """
    if not text_value:
        return text_value
    t = text_value.replace("\r\n", "\n").replace("\r", "\n")
    t = _DISPLAY_INVISIBLE_SPACES.sub(" ", t)
    # Trailing whitespace off every line -> whitespace-only lines become empty.
    t = "\n".join(line.rstrip() for line in t.split("\n"))
    # 3+ newlines (2+ blank lines) -> exactly one blank line.
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip("\n")


# Anything other than whitespace and characters that render as nothing
# (zero-width spaces/joiners, BOM, soft hyphen, the filler characters mailers
# use to pad preview text, ...).
_VISIBLE_CHAR_RE = re.compile(
    "[^\\s\x00-\x1f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180e"
    "\u200b-\u200f\u202a-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)


def _has_visible_text(value: Optional[str]) -> bool:
    return bool(value) and bool(_VISIBLE_CHAR_RE.search(html.unescape(value)))


# Links and image markers say nothing, so they don't count as text. The length
# limit keeps a mail full of unclosed "[image:" markers from taking minutes.
_LINK_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_LINK_OR_IMAGE_RE = re.compile(
    r"https?://\S+|www\.\S+|\[(?:image|cid)[:\s][^\]\n]{0,200}\]", re.IGNORECASE
)
# "View this email in your browser", "Your mail app does not support HTML", ...
# Such a notice uses these words and nothing else; a name, a number or any
# other word means the text part says something of its own.
_NOTICE_KEYWORDS = {"browser", "online", "web", "webpage", "html", "viewing"}
_NOTICE_WORDS = _NOTICE_KEYWORDS | set("""
    a an and app application are as be can cannot client click contains correctly could display displayed
    displaying do does doesn don e email enable for format formatted having here how if images in internet into
    is isn it link looks mail message messages newsletter no not of on open or our page paste please problems
    program properly read reader reading see seeing show software support supported supports t that the this to
    trouble unable unsubscribe use using version view viewer viewing want with you your
""".split())
_QUOTED_MAIL_RE = re.compile(
    r"<blockquote\b|gmail_quote|yahoo_quoted|divRplyFwdMsg|appendonsend|moz-cite-prefix|protonmail_quote|"
    r"OutlookMessageHeader|border-top:\s*solid\s+#(?:E1E1E1|B5C4DF)", re.IGNORECASE
)
_SHORT_TEXT_CHARS = 300  # same limit as the cron parser


def _letters(value: str) -> int:
    return sum(ch.isalnum() for ch in _LINK_OR_IMAGE_RE.sub(" ", value))


def _html_for_short_text(body_text: str, body_html: str) -> Optional[str]:
    """The HTML part as plain text when the text part is only a line such as
    "View in browser", otherwise None.

    BUG FIX ("the popup shows only 'View in browser'"): the parser already reads
    the HTML of such an email, but the viewer kept showing the text part.
    """
    plain = html.unescape(body_text)
    shown = _letters(plain)
    if shown >= _SHORT_TEXT_CHARS:
        return None
    from_html = html_to_text(body_html)
    in_html = _letters(from_html)
    words = set(re.findall(r"\w+", _LINK_OR_IMAGE_RE.sub(" ", plain).lower()))
    links = _LINK_RE.findall(plain)
    if in_html > shown and len(links) <= 1 and words & _NOTICE_KEYWORDS and words <= _NOTICE_WORDS:
        return from_html
    if in_html < max(shown + 40, shown * 1.5):
        return None  # the HTML says nothing more
    # A short message above a quoted older mail stays as the sender wrote it.
    if _QUOTED_MAIL_RE.search(body_html):
        return None
    # Whatever the text part says must still be on screen.
    if words <= set(re.findall(r"\w+", from_html.lower())) and all(link in from_html for link in links):
        return from_html
    return f"{plain.strip()}\n\n{from_html}"


def _build_display_body(body_text: Optional[str], body_html: Optional[str]) -> Optional[str]:
    # BUG FIX ("Raw Email Viewer shows a blank email"): a text part holding
    # only spaces/invisible characters, or HTML with no text in it, used to win
    # over a perfectly good body_html. Same rule as the cron parser's
    # _choose_body().
    if body_text and body_html and not _has_visible_text(html_to_text(body_text)):
        from_html = html_to_text(body_html)
        if _has_visible_text(from_html):
            return _tidy_display_text(from_html)
    # A real plain-text body needs no conversion. Same "does this actually
    # look like plain text or is it HTML sitting in the wrong column"
    # check clean_requirement_text() itself uses, so a body_text that's
    # actually raw HTML markup (some ingestion paths do this) still gets
    # converted instead of dumped verbatim.
    if body_text and "<html" not in body_text.lower() and "<body" not in body_text.lower():
        return _tidy_display_text((body_html and _html_for_short_text(body_text, body_html)) or body_text)
    if body_text:
        return _tidy_display_text(html_to_text(body_text))
    if body_html:
        return _tidy_display_text(html_to_text(body_html))
    return None


async def _assert_gmail_email_visible(db: AsyncSession, current_user: User, email_id: int) -> None:
    """SE-3: a recruiter may open or reparse by id only what the Gmail list
    shows them (public + their own private mail). Same SQL rule as the list."""
    if current_user.role != "RECRUITER":
        return
    params: dict = {"id": email_id}
    rule = public_or_own_sql("ge", await load_account_modes(db), params)
    params["recruiter_email"] = (current_user.email or "").lower().strip()
    hidden = (await db.execute(
        text(f"SELECT 1 FROM gmail_emails ge WHERE ge.id = :id AND ({rule}) IS NOT TRUE"), params
    )).first()
    if hidden:
        raise HTTPException(status_code=403, detail="Not authorized to open this private email")


@router.get(
    "/api/admin/raw-emails/{email_id}",
    summary="Get raw email — checks gmail_emails first, falls back to emails table",
)
async def get_raw_email(
    email_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    BUG FIX: this docstring previously said raw_email_id is a foreign key
    into `emails.id` — that was backwards and contradicted the confirmed
    truth stated elsewhere in this same codebase (pipeline.py,
    requirements_sync.py, and this file's own get_gmail_emails endpoint
    below): requirements.raw_email_id references gmail_emails.id,
    CONFIRMED via pg_constraint. That wrong comment is the likely reason
    models.py's FK got "corrected" back to emails.id at least once —
    trust this codebase's other three confirmations over any comment
    that disagrees with them.

    Checks gmail_emails first since that's where raw_email_id actually
    points; falls back to the emails table only for any legacy rows that
    predate this pipeline (there shouldn't be any going forward).

    BUG FIX ("View Raw shows an error for some requirements, works fine
    for others"): the frontend (RequirementsDebugTable.tsx) sends a
    synthetic "req-{requirementId}" id for any requirement with no real
    raw_email_id, per a comment claiming a Next.js reference build's API
    route has special-case handling for that exact prefix — that route
    doesn't exist in this backend; it was never ported. email_id used to
    be typed `int` here, so FastAPI rejected "req-123" with a 422 before
    this function even ran, for every requirement lacking a real linked
    email. Now accepts the id as a string and special-cases that prefix
    with a clean, honest response instead of an error.
    """
    _require_role(current_user, "ADMIN", "RECRUITER", "CONSULTANT")

    if email_id.startswith("req-"):
        return {
            "source": "none",
            "id": email_id,
            "subject": None,
            "from_address": None,
            "fetched_at": None,
            "body_text": None,
            "body_html": None,
            # The frontend's fetchRawEmail checks `raw.body` first, before
            # falling back through body_text/body_html to a generic
            # "(empty)" — adding this key directly is what actually
            # surfaces this message, rather than the two cases (never
            # had a linked email vs. a linked email with a genuinely
            # empty body) looking identical to the person viewing it.
            "body": "No email is linked to this requirement.",
            "processed": False,
        }

    try:
        email_id_int = int(email_id)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid email id: {email_id!r}")
    # BUG FIX: this endpoint used to block CONSULTANT entirely, so the
    # "View Raw" button on the consultant's own Requirements page always
    # 403'd. Consultants can view raw email content, but ONLY for a
    # requirement they're actually matched to — not arbitrary emails by ID.
    if current_user.role == "CONSULTANT":
        from models import Consultant, RequirementConsultantMatch
        cons_result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        consultant = cons_result.scalars().first()
        if not consultant:
            raise HTTPException(status_code=403, detail="No consultant profile found.")
        owned_reqs = (await db.execute(
            select(Requirement)
            .join(RequirementConsultantMatch, RequirementConsultantMatch.requirement_id == Requirement.id)
            .where(Requirement.raw_email_id == email_id_int, RequirementConsultantMatch.consultant_id == consultant.id)
        )).scalars().all()
        if not owned_reqs:
            raise HTTPException(status_code=403, detail="This email isn't linked to a requirement matched to you.")
        # SE-3: and not when that requirement is private to another recruiter.
        for req in owned_reqs:
            if await can_view_mailbox_item(db, current_user, req.mode, req.account_email):
                break
        else:
            raise HTTPException(status_code=403, detail="Not authorized to open this private email")

    await _assert_gmail_email_visible(db, current_user, email_id_int)

    result = await db.execute(
        text("""
            SELECT id, account_id, account_email, message_id, uid, folder,
                   subject, from_address, from_name, to_addresses, cc_addresses,
                   bcc_addresses, reply_to, body_text, body_html, date,
                   is_read, is_starred, has_attachments, attachments, labels,
                   thread_id, raw_headers, fetched_at, category, priority,
                   processed, classified_at, classifier_tier, job_posting_id, status_desc, reason,
                   EXISTS (SELECT 1 FROM requirements r WHERE r.raw_email_id = gmail_emails.id) AS has_requirement
            FROM gmail_emails WHERE id = :id
        """),
        {"id": email_id_int}
    )
    row = result.mappings().first()
    if row:
        return {
            "source": "gmail_emails",
            **dict(row),
            "body": _build_display_body(row["body_text"], row["body_html"]),
        }

    # Fall back to the emails table — this is the correct source for any
    # requirement created after the raw_email_id FK fix.
    email_result = await db.execute(select(Email).where(Email.id == email_id_int))
    email = email_result.scalars().first()
    if not email:
        raise HTTPException(status_code=404, detail="Email not found")
    if current_user.role == "RECRUITER" and not await can_view_mailbox_item(
        db, current_user, None, email.recruiter_email
    ):
        raise HTTPException(status_code=403, detail="Not authorized to open this private email")

    return {
        "source": "emails",
        "id": email.id,
        "account_email": email.recruiter_email,
        "message_id": email.gmail_message_id,
        "thread_id": email.gmail_thread_id,
        "subject": email.subject,
        "from_address": email.sender_email,
        "from_name": email.sender_name,
        "to_addresses": email.to_addresses,
        "cc_addresses": email.cc_addresses,
        "bcc_addresses": email.bcc_addresses,
        "reply_to": email.reply_to_address,
        "body_text": email.body_text,
        "body_html": email.body_html,
        "body": _build_display_body(email.body_text, email.body_html),
        "date": email.received_at,
        "is_read": email.is_read,
        "is_starred": email.is_starred,
        "has_attachments": email.has_attachments,
        "attachments": email.attachment_details,
        "labels": email.gmail_labels,
        "raw_headers": email.raw_headers,
        "fetched_at": email.fetched_at,
        "processed": email.parse_status in ("PARSED", "SKIPPED"),
        "parse_status": email.parse_status,
    }


@router.post(
    "/api/admin/raw-emails/{email_id}/reparse",
    summary="Queue an email for reparse (done by the cron reparse worker)",
)
async def reparse_email(
    email_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Parsing runs only in rap_python_cron. This endpoint marks the
    gmail_emails row with status_desc = 'Reparse Requested'; the
    cron_reparse.py worker picks it up, re-parses it and refreshes /
    re-matches its requirement(s).
    """
    _require_role(current_user, "ADMIN", "RECRUITER")
    await _assert_gmail_email_visible(db, current_user, email_id)

    result = await db.execute(
        text(
            "UPDATE gmail_emails SET status_desc = 'Reparse Requested' "
            # Parsed emails lose their text after 14 days (nightly cleanup).
            "WHERE id = :id AND (body_text IS NOT NULL OR body_html IS NOT NULL) RETURNING id"
        ),
        {"id": email_id},
    )
    if result.first() is None:
        await db.rollback()
        if (await db.execute(text("SELECT 1 FROM gmail_emails WHERE id = :id"), {"id": email_id})).first():
            raise HTTPException(
                status_code=409,
                detail="This email is older than 14 days and its text is archived, so it can't be reparsed.",
            )
        raise HTTPException(status_code=404, detail="Email not found")
    await db.commit()
    _GMAIL_COUNT_CACHE.clear()

    logger.info("Reparse queued for gmail_emails.id=%s by user=%s", email_id, current_user.email)
    return {
        "success": True,
        "message": "Reparse queued — the requirement will refresh in a few seconds.",
        "status_desc": "Reparse Requested",
    }


# BUG FIX ("date_from shows a full UTC timestamp in the Network tab, and
# the filtered results were wrong" — confirmed: date_from=2026-08-27
# T00:00:00Z, off from the actual start of that CST calendar day): this
# endpoint used to require the CALLER to build a full ISO timestamp
# (date_from.replace("Z", "+00:00") then datetime.fromisoformat(...)) —
# the frontend was doing that by naively appending "T00:00:00Z", silently
# treating the date as UTC midnight when every caller actually means a
# CST (US Central) calendar day. Now accepts a bare "YYYY-MM-DD" (as
# well as still accepting a full timestamp, for any other caller that
# already sends one) and does the CST conversion here instead, matching
# the same interval this admin team already works in everywhere else in
# this app. A bare date_from becomes the start of that day in CST; a
# bare date_to becomes the end of that same day in CST (23:59:59.999999)
# — not the start of it, since date <= :date_to would otherwise exclude
# nearly the entire day. Uses a real IANA zone (America/Chicago) rather
# than a fixed offset so the CST (UTC-6) / CDT (UTC-5) daylight-saving
# switch is handled automatically.
#
# NOTE: this is intentionally CST, not IST — confirmed as the correct
# convention for this endpoint (matches phase8.py's separate, established
# _CST_ZONE for this admin area's other date filters). The caller
# (admin.api.ts's countEmailsIngestedToday()) must send a CST-based date
# key, not an IST one — see that file's own fix for the matching half of
# this. Sending an IST date key here, against this CST interpretation,
# reintroduces a ~10.5 hour window mismatch and undercounts "today" for
# roughly the first third of the IST calendar day.
_CST_ZONE = ZoneInfo("America/Chicago")


def _parse_admin_date_filter(value: str, end_of_day: bool) -> datetime:
    value = value.strip()
    if "T" in value or " " in value:
        # Already a full timestamp — parse as before, unchanged.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    cst_naive = datetime.fromisoformat(value)
    if end_of_day:
        cst_naive = cst_naive.replace(hour=23, minute=59, second=59, microsecond=999999)
    cst_aware = cst_naive.replace(tzinfo=_CST_ZONE)
    return cst_aware.astimezone(timezone.utc)


def _apply_gmail_search(where_clauses: list, params: dict, search: Optional[str], search_body: bool) -> None:
    """Search filter shared by the Gmail emails list and its status counts."""
    if search:
        # BUG FIX ("search shows 'no results' for a requirement that
        # genuinely exists" -- confirmed real case): only subject,
        # from_address, and from_name were ever searched -- never the
        # actual email body. That works whenever the search term happens
        # to be repeated in the subject line (common for role names,
        # since many recruiters put the title there), and silently fails
        # for anything only present in the body -- a skill, a client
        # name, a role phrased differently in the body than the subject,
        # or a subject that's just a generic "Urgent Requirement" with no
        # identifying text at all. Adding body_text/body_html so a real
        # match anywhere in the email is actually found.
        #
        # BUG FIX ("no results for SOME requirements, even when the
        # subject text is clearly right there" -- confirmed real case):
        # a subject/body originating from an HTML email frequently
        # contains &nbsp; entities, which decode to U+00A0 (a NON-
        # BREAKING space), not a regular space (U+0020). It renders
        # visually identical to a normal space in any UI, so a person
        # typing a search term with an ordinary keyboard space at that
        # word boundary produces a search string that is byte-for-byte
        # different from the stored text at exactly that point --
        # ILIKE's substring match is exact about whitespace, so it
        # silently fails right there even though the text "obviously"
        # matches to the eye. The same HTML-to-text flattening can also
        # leave runs of multiple consecutive spaces where a person would
        # only type one. Normalizing BOTH sides -- the stored columns
        # (regexp_replace, converting nbsp to a plain space and
        # collapsing whitespace runs) and the incoming search term
        # (same normalization in Python, right below) -- means a person
        # can search with ordinary single spaces and match regardless of
        # what invisible whitespace variant the source HTML happened to
        # decode into.
        #
        # BUG FIX ("Mainframe Automation Engineer" -- an exact, plain-
        # looking SUBJECT, already parsed and visibly sitting in the
        # list -- returned "No matching emails found"): confirmed via a
        # live query test that chr(160) (plain NBSP) was only ONE of
        # several Unicode characters that render as an ordinary-looking
        # (or entirely invisible) space but are byte-for-byte different
        # from U+0020. Subjects that pass through Word/Outlook
        # autocorrect, ATS templates, or copy-pasted job titles commonly
        # carry narrow no-break spaces (U+202F), thin/figure/punctuation
        # spaces (U+2000-U+200A), ideographic space (U+3000), Ogham space
        # mark (U+1680), or genuinely invisible characters like zero-
        # width space (U+200B), zero-width joiner/non-joiner (U+200C/D),
        # word joiner (U+2060), and the zero-width no-break
        # space/BOM (U+FEFF). None of these are matched by Postgres's
        # regex \s (ASCII-only, unlike Python's), so each one slipped
        # straight through the old chr(160)-only fix and broke the
        # search at exactly that word boundary -- same failure mode as
        # the original nbsp bug, just a different character. Folding
        # this whole set to a plain space (not stripping them outright --
        # removing a zero-width character between two words would glue
        # them into one word and reintroduce the same false-negative)
        # before collapsing whitespace runs closes the entire class of
        # "looks like a space, isn't a space" bug at once, on both the
        # column side (SQL) and the search term side (Python, below).
        #
        # BUG FIX ("search shows 'No matching emails found' even though the
        # row is visibly on the page"): the previous fix ran TWO
        # regexp_replace() passes over every column -- including the full
        # body_html -- for every row, twice per request (COUNT + page).
        # Benchmarked at ~10s per query on 5k emails, so ~20s+ per request,
        # past the frontend's 30s fetch timeout once the table grows. The
        # timed-out request left the list empty, which the UI rendered as
        # "No matching emails found".
        #
        # Same whitespace robustness, no per-row regex: the SEARCH TERM is
        # split into words and joined with '%' (e.g. "Java Developer" ->
        # %Java%Developer%). Whatever sits between the words in the stored
        # text -- NBSP, narrow NBSP, zero-width space, double spaces -- is
        # absorbed by the '%' wildcard, so no column normalization is
        # needed. body_html is only searched when body_text is empty
        # (body_text already holds the same content as plain text).
        # Benchmarked at ~0.18s on the same 5k-email dataset.
        _INVISIBLE_SPACE_CHARS = (
            "\u00A0\u1680\u180E\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
            "\u2007\u2008\u2009\u200A\u200B\u200C\u200D\u202F\u205F\u3000"
            "\u2060\uFEFF"
        )
        _search_table = str.maketrans({c: " " for c in _INVISIBLE_SPACE_CHARS})
        # EXACT-PHRASE FIX ("Senior ServiceNow Developer REMOTE" also
        # returned "...Developer 100% Remote", "...FSO Developer || Remote",
        # etc.): the previous %word%word% ILIKE pattern allowed ANY text
        # between the search words. Now a case-insensitive regex (~*) where
        # the words must be separated ONLY by whitespace -- ordinary spaces
        # or any of the invisible/lookalike spaces above (NBSP, narrow NBSP,
        # zero-width space, ...), one or more of them. So the phrase must
        # appear exactly, but invisible-space and double-space variants
        # still match. Every non-alphanumeric character the user types --
        # ( ) + : & | – etc. -- is backslash-escaped so it matches
        # literally, not as regex syntax. pg_trgm GIN indexes support ~*,
        # so the existing ix_gmail_emails_*_trgm indexes are still used.
        _ws_class = (
            r"[[:space:]\u00A0\u1680\u180E\u2000-\u200D\u202F\u205F\u3000\u2060\uFEFF]+"
        )
        _words = [
            re.sub(r"([^0-9A-Za-z])", r"\\\1", w)
            for w in search.translate(_search_table).split()
        ]
        # MERGE RESOLUTION (HEAD vs 1196aa0): kept HEAD's indexed whole-field
        # regex match for subject / from_address / from_name. 1196aa0's
        # regexp_replace(...) ILIKE :search clause was dropped: it could not
        # use the pg_trgm indexes (full-table regex on 253k rows), and ANDed
        # with this clause it compared a regex pattern via ILIKE, so every
        # search would have returned nothing. Its search_body opt-in is kept
        # below: when search_body=true, the body is ALSO searched for the
        # phrase anywhere in body_text (unanchored -- a body never equals the
        # search). No index covers the body, so this is slow on a large
        # table; it only runs when explicitly requested. Default (false) is
        # fast: subject / sender only.
        if _words:
            _clause = (
                "(subject ~* :search"
                " OR from_address ~* :search"
                " OR from_name ~* :search"
            )
            if search_body:
                _clause += " OR body_text ~* :search_phrase"
                params["search_phrase"] = _ws_class.join(_words)
            where_clauses.append(_clause + ")")
            # PARTIAL MATCH (default): the phrase may appear ANYWHERE in the
            # subject / sender address / sender name, so "Alteryx" finds
            # "BI with Alteryx Developer - Charlotte, NC". Words of a
            # multi-word search must still be adjacent and in order,
            # separated only by whitespace (incl. the invisible variants).
            # Unanchored ~* still uses the pg_trgm GIN indexes.
            params["search"] = _ws_class.join(_words)
            # EXACT-FIRST RANKING: the old whole-field pattern (anchored
            # ^...$, leading/trailing whitespace tolerated) is kept as a
            # SECOND parameter, used only by the list endpoint's ORDER BY so
            # rows whose entire subject / sender equals the search sort
            # above the merely-containing rows. It never filters anything.
            _ws_opt = _ws_class[:-1] + "*"
            params["search_exact"] = "^" + _ws_opt + _ws_class.join(_words) + _ws_opt + "$"


# PERF: the status dropdown used to send one list request per status (6
# COUNT queries + 6 ordered row queries). One query now counts them all.
# BE-6: the Gmail counts scan the whole table and are asked for on every poll.
_GMAIL_COUNT_CACHE: dict = {}
_GMAIL_COUNT_TTL_SECONDS = 60


async def _cached_gmail_count(kind: str, where_sql: str, params: dict, compute):
    """Cached per filter and per caller scope (both are in where_sql/params)."""
    key = (kind, where_sql, tuple(sorted((k, str(v)) for k, v in params.items() if k not in ("limit", "offset"))))
    now = time.monotonic()
    hit = _GMAIL_COUNT_CACHE.get(key)
    if hit and now - hit[0] < _GMAIL_COUNT_TTL_SECONDS:
        return hit[1]
    value = await compute()
    if len(_GMAIL_COUNT_CACHE) >= 200:
        _GMAIL_COUNT_CACHE.clear()
    _GMAIL_COUNT_CACHE[key] = (now, value)
    return value


@router.get("/api/admin/gmail-emails/status-counts", summary="Gmail emails count per status")
async def get_gmail_email_status_counts(
    search: Optional[str] = None,
    search_body: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")
    where_clauses: list = []
    params: dict = {}
    _apply_gmail_search(where_clauses, params, search, search_body)
    # Scope to current_user: RECRUITER only sees public + their own private emails
    if current_user.role == "RECRUITER":
        user_email = (current_user.email or "").lower().strip()
        where_clauses.append(
            public_or_own_sql("ge", await load_account_modes(db), params)
        )
        params["recruiter_email"] = user_email

    where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

    async def _compute():
        if not where_sql:
            # Fast path using the ix_gmail_emails_status_desc B-tree index
            rows = (await db.execute(text("""
                SELECT status_desc, COUNT(*) AS cnt
                FROM gmail_emails
                GROUP BY status_desc
            """))).mappings().all()
            counts = {r["status_desc"]: int(r["cnt"]) for r in rows}
            total = sum(counts.values())
            return {
                "": total,
                "Parsed": counts.get("Parsed", 0),
                "Parsed - Dup": counts.get("Parsed - Dup", 0),
                "Parsed - NR": counts.get("Parsed - NR", 0),
                "Pending": counts.get("Pending", 0),
                "Failed": counts.get("Failed", 0) + counts.get("Failed - Needs Review", 0),
            }

        row = (await db.execute(text(f"""
            SELECT
                COUNT(*) AS all_count,
                COUNT(*) FILTER (WHERE t.status_desc = 'Parsed' OR (t.is_open AND t.is_done)) AS parsed,
                COUNT(*) FILTER (WHERE t.status_desc = 'Parsed - Dup') AS parsed_dup,
                COUNT(*) FILTER (WHERE t.status_desc = 'Parsed - NR') AS parsed_nr,
                COUNT(*) FILTER (WHERE t.is_open AND NOT t.is_done) AS pending,
                COUNT(*) FILTER (WHERE t.status_desc IN ('Failed', 'Failed - Needs Review')) AS failed
            FROM (
                SELECT ge.status_desc,
                       (ge.status_desc IS NULL OR ge.status_desc = 'Pending') AS is_open,
                       ((ge.status_desc IS NULL AND COALESCE(ge.processed, false) = true)
                        OR EXISTS (SELECT 1 FROM requirements r WHERE r.raw_email_id = ge.id)) AS is_done
                FROM gmail_emails ge
                {where_sql}
            ) t
        """), params)).mappings().one()
        return {
            "": int(row["all_count"]),
            "Parsed": int(row["parsed"]),
            "Parsed - Dup": int(row["parsed_dup"]),
            "Parsed - NR": int(row["parsed_nr"]),
            "Pending": int(row["pending"]),
            "Failed": int(row["failed"]),
        }

    return await _cached_gmail_count("status", where_sql, params, _compute)


@router.get(
    "/api/admin/gmail-emails",
    summary="Get all emails from gmail_emails table — all columns included",
)
async def get_gmail_emails(
    page: int = 1,
    page_size: int = 20,
    account_email: Optional[str] = None,
    category: Optional[str] = None,
    processed: Optional[bool] = None,
    search: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    # light=true: list view only — skip the heavy body/header/address columns
    # (the View modal fetches the full email via /api/admin/raw-emails/{id}).
    light: bool = False,
    # search_body=true also searches the email body (slow on a large table).
    # Default: subject / from name / from address only — fast.
    search_body: bool = False,
    # Status Desc dropdown: Parsed | Parsed - Dup | Parsed - NR | Pending | Failed
    status_desc: Optional[str] = None,
    count_only: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")

    page = max(1, page)
    page_size = max(1, min(page_size, 200))

    _ALLOWED_STATUS_DESC = {"Parsed", "Parsed - Dup", "Parsed - NR", "Pending", "Failed"}
    # Multi-select: comma-separated, e.g. "Parsed,Pending"
    status_list = [s.strip() for s in (status_desc or "").split(",") if s.strip()]
    bad = [s for s in status_list if s not in _ALLOWED_STATUS_DESC]
    if bad:
        raise HTTPException(
            status_code=422,
            detail=f"status_desc must be one of: {sorted(_ALLOWED_STATUS_DESC)}",
        )

    # Build WHERE clause
    where_clauses = []
    params = {"limit": page_size, "offset": (page - 1) * page_size}

    if account_email:
        where_clauses.append("account_email = :account_email")
        params["account_email"] = account_email
    if category:
        where_clauses.append("category = :category")
        params["category"] = category
    if processed is not None:
        where_clauses.append("processed = :processed")
        params["processed"] = processed
    if status_list:
        # Mirrors the page's emailStatusLabel(): a Pending/NULL row that has a
        # Requirement displays as Parsed. `processed` alone does not count for a
        # 'Pending' row: the classifier sets it before the parser has read the mail.
        # Only old rows with no status at all still rely on it.
        _done = (
            "((ge.status_desc IS NULL AND COALESCE(ge.processed, false) = true)"
            " OR EXISTS (SELECT 1 FROM requirements r WHERE r.raw_email_id = ge.id))"
        )
        _open = "(ge.status_desc IS NULL OR ge.status_desc = 'Pending')"
        status_parts = []
        for i, st in enumerate(status_list):
            if st == "Parsed":
                status_parts.append(f"(ge.status_desc = 'Parsed' OR ({_open} AND {_done}))")
            elif st == "Pending":
                status_parts.append(f"({_open} AND NOT {_done})")
            elif st == "Failed":
                # Includes emails the parser gave up on.
                status_parts.append("ge.status_desc IN ('Failed', 'Failed - Needs Review')")
            else:
                status_parts.append(f"ge.status_desc = :status_desc_{i}")
                params[f"status_desc_{i}"] = st
        where_clauses.append("(" + " OR ".join(status_parts) + ")")
    _apply_gmail_search(where_clauses, params, search, search_body)
    if date_from:
        where_clauses.append("date >= :date_from")
        try:
            params["date_from"] = _parse_admin_date_filter(date_from, end_of_day=False)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid date_from format: {date_from}")
    if date_to:
        where_clauses.append("date <= :date_to")
        try:
            params["date_to"] = _parse_admin_date_filter(date_to, end_of_day=True)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid date_to format: {date_to}")

    _modes = await load_account_modes(db)

    # Scope to current_user: RECRUITER only sees public + their own private emails
    if current_user.role == "RECRUITER":
        user_email = (current_user.email or "").lower().strip()
        where_clauses.append(
            public_or_own_sql("ge", _modes, params)
        )
        params["recruiter_email"] = user_email

    where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

    # Count total
    async def _count():
        return (await db.execute(
            text(f"SELECT COUNT(*) FROM gmail_emails ge {where_sql}"),
            params
        )).scalar_one()

    # Only the number-only poll is cached; a list page counts afresh.
    total = await (_cached_gmail_count("total", where_sql, params, _count) if count_only else _count())

    # PERF: callers that only need the number (dashboard / "Ingested Today")
    # skip the ordered row query entirely.
    if count_only:
        return {"data": [], "total": total, "page": page, "page_size": page_size,
                "total_pages": math.ceil(total / page_size) if total else 0}

    # BUG FIX ("new mail not showing immediately"): this sorted by ge.date
    # — the sender's own "Date:" header, copied through as-is from the
    # source email. That value is out of our control and has already
    # shown up skewed (the Gmail admin page displayed a "received" email
    # dated hours in the future — see fmtDate's own history). A newly-
    # ingested email with an off header date can sort anywhere in this
    # list instead of at the top, so it doesn't appear "immediately" even
    # though the row landed in the table the moment it was fetched.
    # ge.fetched_at is OUR OWN timestamp, stamped by this app at ingestion
    # time — it's reliably monotonic, so ordering by it guarantees the
    # most-recently-ingested mail is always first. Falls back to ge.date
    # only for legacy rows that predate fetched_at being populated.
    if light:
        select_cols = """
            ge.id, ge.account_email, ge.mode, ge.subject, ge.from_address, ge.from_name,
                   ge.date, ge.fetched_at, ge.category, ge.processed,
                   ge.status_desc, ge.reason,"""
    else:
        select_cols = """
            ge.id, ge.account_id, ge.account_email, ge.mode, ge.message_id, ge.uid, ge.folder,
                   ge.subject, ge.from_address, ge.from_name, ge.to_addresses, ge.cc_addresses,
                   ge.bcc_addresses, ge.reply_to, ge.body_text, ge.body_html, ge.date,
                   ge.is_read, ge.is_starred, ge.has_attachments, ge.attachments, ge.labels,
                   ge.thread_id, ge.raw_headers, ge.fetched_at, ge.category, ge.priority,
                   ge.processed, ge.classified_at, ge.classifier_tier, ge.job_posting_id,
                   ge.status_desc, ge.reason,"""

    # Search active: rows whose WHOLE subject / sender equals the search sort
    # first, then everything that merely contains it; each group keeps the
    # normal newest-first order (id as a final tiebreak so paging is stable).
    # No search: ordering is exactly as before.
    if "search_exact" in params:
        order_sql = (
            "CASE WHEN (ge.subject ~* :search_exact"
            " OR ge.from_address ~* :search_exact"
            " OR ge.from_name ~* :search_exact) THEN 0 ELSE 1 END,"
            " COALESCE(ge.fetched_at, ge.date) DESC, ge.id DESC"
        )
    else:
        order_sql = "COALESCE(ge.fetched_at, ge.date) DESC"

    result = await db.execute(
        text(f"""
            SELECT {select_cols}
                   EXISTS (
                       SELECT 1 FROM requirements r WHERE r.raw_email_id = ge.id
                   ) AS has_requirement
            FROM gmail_emails ge
            {where_sql}
            ORDER BY {order_sql}
            LIMIT :limit OFFSET :offset
        """),
        params
    )
    rows = result.mappings().all()

    # Show the account's live mode (the per-row copy is no longer rewritten
    # when an admin flips an account).
    data = []
    for row in rows:
        d = dict(row)
        d["mode"] = effective_mode(d.get("mode"), d.get("account_email"), _modes)
        data.append(d)

    return {
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0
    }


# ---------------------------------------------------------------------------
# Gmail Accounts endpoints — reads from gmail_accounts table
# All columns included as per table structure
# ---------------------------------------------------------------------------

class UpdateGmailAccountModeRequest(BaseModel):
    mode: str = Field(..., pattern="^(public|private)$")


@router.get(
    "/api/admin/gmail-accounts",
    summary="Get all Gmail accounts — all columns included",
)
async def get_gmail_accounts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    result = await db.execute(
        text("""
            SELECT id, email, label, full_name, phone,
                   skills, resume_url, imap_host, imap_port,
                   mode, active, last_synced, last_uid,
                   sync_errors, created_at, updated_at
            FROM gmail_accounts
            ORDER BY id
        """)
    )
    rows = result.mappings().all()
    return {"data": [dict(row) for row in rows], "total": len(rows)}


@router.patch(
    "/api/admin/gmail-accounts/{account_id}/mode",
    summary="Update Gmail account mode (public or private)",
)
async def update_gmail_account_mode(
    account_id: int,
    payload: UpdateGmailAccountModeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    target_mode = payload.mode.lower().strip()
    if target_mode not in ("public", "private"):
        raise HTTPException(status_code=422, detail="Mode must be 'public' or 'private'")

    # Only the account row changes. The mode is NOT copied onto gmail_emails /
    # requirements any more: every reader resolves it from gmail_accounts at
    # read time (see account_mode.py), so this is a one-row update that is
    # instant even for an account with hundreds of thousands of emails.
    # (Run migration 2026_11_11_gmail_account_mode_single_source.sql first so
    # the old row-rewriting trigger no longer fires on a mode change.)
    res = await db.execute(
        text("""
            UPDATE gmail_accounts
            SET mode = :mode, updated_at = NOW()
            WHERE id = :id
            RETURNING id, email, mode
        """),
        {"id": account_id, "mode": target_mode},
    )
    row = res.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Gmail account not found")

    await db.commit()
    _GMAIL_COUNT_CACHE.clear()
    logger.info("Admin %s updated gmail_account id=%s mode to '%s'", current_user.email, account_id, target_mode)
    return {"success": True, "account": dict(row)}


# ---------------------------------------------------------------------------
# Gmail Sync Logs endpoints — reads from gmail_sync_logs table
# ---------------------------------------------------------------------------

@router.get(
    "/api/admin/gmail-sync-logs",
    summary="Get Gmail sync logs",
)
async def get_gmail_sync_logs(
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")

    page = max(1, page)
    page_size = max(1, min(page_size, 200))

    count_result = await db.execute(text("SELECT COUNT(*) FROM gmail_sync_logs"))
    total = count_result.scalar_one()

    result = await db.execute(
        text("""
            SELECT id, account_id, account_email, started_at,
                   finished_at, emails_found, emails_saved,
                   status, error_msg, duration_ms
            FROM gmail_sync_logs
            ORDER BY started_at DESC
            LIMIT :limit OFFSET :offset
        """),
        {"limit": page_size, "offset": (page - 1) * page_size}
    )
    rows = result.mappings().all()

    return {
        "data": [dict(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0
    }