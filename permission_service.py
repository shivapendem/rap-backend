# permission_service.py
# ---------------------------------------------------------------------------
# Phase 7 - Permission Service
# Validates who can apply for which consultant/requirement
# ---------------------------------------------------------------------------

import os
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from email_template import extract_extension_digits, extract_extension_base


def _read_application_window_days() -> int:
    try:
        days = int(os.getenv("APPLICATION_WINDOW_DAYS", "2"))
    except ValueError:
        return 2
    return days if days > 0 else 2


# A consultant can apply to a job for this many days after being matched to it
# (2 = 48 hours).
APPLICATION_WINDOW_DAYS = _read_application_window_days()


def is_open_for_application(matched_at, received_date=None, created_at=None) -> bool:
    """The one rule for how long an application is allowed, for every role.
    Counted from when the consultant was first matched to the job. A consultant
    who was never matched has no such date, so the job's received date is used."""
    start = matched_at or received_date or created_at
    if start is None:
        return True
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - start <= timedelta(days=APPLICATION_WINDOW_DAYS)


def application_closed_message(matched_at) -> str:
    days = f"{APPLICATION_WINDOW_DAYS} day{'' if APPLICATION_WINDOW_DAYS == 1 else 's'}"
    since = "being matched to it" if matched_at else "receiving it when the consultant isn't matched to it"
    return f"Applications for this job are closed. You can only apply within {days} of {since}."


async def assert_open_for_application(db: AsyncSession, requirement_id, consultant_id) -> None:
    """409 when this consultant's time to apply to this requirement has passed.
    No requirement (or it was deleted) -> nothing to check."""
    if not requirement_id:
        return
    from models import Requirement, RequirementConsultantMatch as Match
    row = (await db.execute(
        select(Match.created_at.label("matched_at"), Requirement.received_date, Requirement.created_at)
        .select_from(Requirement)
        .outerjoin(Match, (Match.requirement_id == Requirement.id) & (Match.consultant_id == consultant_id))
        .where(Requirement.id == requirement_id)
    )).first()
    if row is not None and not is_open_for_application(*row):
        raise HTTPException(status_code=409, detail=application_closed_message(row.matched_at))


async def open_application_pairs(db: AsyncSession, pairs) -> set:
    """Which (requirement_id, consultant_id) pairs may still be applied to, for
    the Retry buttons. No requirement (or it was deleted) -> no limit."""
    from models import Requirement, RequirementConsultantMatch as Match
    pairs = set(pairs)
    requirement_ids = {r for r, _ in pairs if r}
    if not requirement_ids:
        return pairs
    dates = {
        r.id: (r.received_date, r.created_at) for r in (await db.execute(
            select(Requirement.id, Requirement.received_date, Requirement.created_at)
            .where(Requirement.id.in_(requirement_ids))
        )).all()
    }
    matched_at = {
        (m.requirement_id, m.consultant_id): m.created_at for m in (await db.execute(
            select(Match.requirement_id, Match.consultant_id, Match.created_at).where(
                Match.requirement_id.in_(requirement_ids),
                Match.consultant_id.in_({c for _, c in pairs if c}),
            )
        )).all()
    }
    return {
        p for p in pairs
        if p[0] not in dates or is_open_for_application(matched_at.get(p), *dates[p[0]])
    }


async def open_requirement_ids(db: AsyncSession, current_user, requirements, consultant_ids=None) -> set:
    """Which of these requirements the caller can still apply to, for the Apply
    buttons. A consultant: their own match. Admin / recruiter: open while at least
    one consultant (of consultant_ids, when given) can still be applied for."""
    from sqlalchemy import func
    from models import Consultant, RequirementConsultantMatch as Match
    if not requirements:
        return set()
    query = (
        select(Match.requirement_id, func.max(Match.created_at))
        .where(Match.requirement_id.in_([r.id for r in requirements]))
        .group_by(Match.requirement_id)
    )
    own = current_user.role == "CONSULTANT"
    if own:
        query = query.join(Consultant, Consultant.id == Match.consultant_id).where(Consultant.user_id == current_user.id)
    else:
        query = query.where(Match.status != "APPLIED")
        if consultant_ids:
            query = query.where(Match.consultant_id.in_(consultant_ids))
    latest = dict((await db.execute(query)).tuples().all())
    return {
        r.id for r in requirements
        if is_open_for_application(latest.get(r.id), r.received_date, r.created_at)
        # Someone not matched yet can still be applied for while the job is new.
        or (not own and is_open_for_application(None, r.received_date, r.created_at))
    }


async def resolve_apply_consultant(
    db: AsyncSession,
    current_user,
    consultant_id: int = None,
):
    """
    Resolve which consultant to apply for based on logged-in user role.

    - CONSULTANT → applies for themselves (ignore consultant_id)
    - RECRUITER  → must specify consultant_id from their assigned list
    - ADMIN      → can specify any consultant_id
    """
    from models import Consultant, RecruiterConsultant, User

    if current_user.role == "CONSULTANT":
        result = await db.execute(
            select(Consultant).join(User, User.id == Consultant.user_id).where(
                Consultant.user_id == current_user.id,
                Consultant.status == "ACTIVE",
                User.is_authorized == True
            )
        )
        consultant = result.scalars().first()
        if not consultant:
            raise HTTPException(
                status_code=404,
                detail="Consultant profile not found for this user.",
            )
        return consultant

    elif current_user.role == "RECRUITER":
        if not consultant_id:
            raise HTTPException(
                status_code=400,
                detail="Recruiter must specify consultant_id.",
            )
        result = await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )
        if not result.scalars().first():
            raise HTTPException(
                status_code=403,
                detail="You are not assigned to this consultant.",
            )
        result = await db.execute(
            select(Consultant).join(User, User.id == Consultant.user_id).where(
                Consultant.id == consultant_id,
                Consultant.status == "ACTIVE",
                User.is_authorized == True
            )
        )
        consultant = result.scalars().first()
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found.")
        return consultant

    elif current_user.role == "ADMIN":
        if not consultant_id:
            raise HTTPException(
                status_code=400,
                detail="Admin must specify consultant_id.",
            )
        result = await db.execute(
            select(Consultant).join(User, User.id == Consultant.user_id).where(
                Consultant.id == consultant_id,
                Consultant.status == "ACTIVE",
                User.is_authorized == True
            )
        )
        consultant = result.scalars().first()
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found.")
        return consultant

    raise HTTPException(status_code=403, detail="Insufficient permissions to apply.")


async def own_private_mailboxes(db: AsyncSession, current_user) -> set:
    """Private mailboxes a non-admin may see: their own email and, for a
    consultant, those of the recruiters they are assigned to."""
    emails = {(current_user.email or "").lower().strip()}
    if current_user.role == "CONSULTANT":
        from models import Consultant, RecruiterConsultant, User
        consultant = (await db.execute(
            select(Consultant).where(Consultant.user_id == current_user.id)
        )).scalars().first()
        if consultant:
            recruiter_ids = set((await db.execute(
                select(RecruiterConsultant.recruiter_id).where(
                    RecruiterConsultant.consultant_id == consultant.id,
                    RecruiterConsultant.is_active == True,
                )
            )).scalars().all())
            if consultant.sales_recruiter_user_id:
                recruiter_ids.add(consultant.sales_recruiter_user_id)
            rows = (await db.execute(select(User.email).where(User.id.in_(recruiter_ids)))).scalars().all()
            emails |= {(e or "").lower().strip() for e in rows}
    emails.discard("")
    return emails


async def can_view_mailbox_item(db: AsyncSession, current_user, mode, account_email) -> bool:
    """SE-3 / SE-9: the public / private rule for one requirement or email.

    Public -> everyone. Private -> admins, the owner of the mailbox it came
    from, and consultants assigned to that owner.
    """
    from account_mode import load_account_modes, effective_mode

    if current_user.role == "ADMIN":
        return True
    owner = (account_email or "").lower().strip()
    if effective_mode(mode, owner, await load_account_modes(db)) != "private":
        return True
    return owner in await own_private_mailboxes(db, current_user)


async def assert_requirement_visible(db: AsyncSession, current_user, requirement) -> None:
    """403 when this requirement is private and not the caller's to use."""
    if not await can_view_mailbox_item(db, current_user, requirement.mode, requirement.account_email):
        raise HTTPException(status_code=403, detail="Not authorized to use this private requirement.")


async def assert_can_apply_to(db: AsyncSession, current_user, requirement_id, consultant_id) -> None:
    """Before sending an application: the requirement must be visible to the
    caller and still open for this consultant. No requirement on the email ->
    nothing to check."""
    if not requirement_id:
        return
    from models import Requirement
    requirement = (await db.execute(
        select(Requirement).where(Requirement.id == requirement_id)
    )).scalars().first()
    if requirement is None:
        raise HTTPException(status_code=404, detail="Requirement not found.")
    await assert_requirement_visible(db, current_user, requirement)
    await assert_open_for_application(db, requirement_id, consultant_id)


async def check_duplicate_application(
    db: AsyncSession,
    requirement_id: int,
    consultant_id: int,
) -> None:
    """Raise 409 if a non-FAILED application already exists for same requirement+consultant."""
    from models import Application

    result = await db.execute(
        select(Application).where(
            Application.requirement_id == requirement_id,
            Application.consultant_id == consultant_id,
            Application.status != "FAILED",
        )
    )
    existing = result.scalars().first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Application already submitted. Current status: {existing.status}",
        )


async def get_sales_recruiter_email(db: AsyncSession, consultant) -> str:
    """Get CC email for sales recruiter. Falls back to empty string."""
    from models import User

    if not consultant.sales_recruiter_user_id:
        return ""
    result = await db.execute(
        select(User).where(User.id == consultant.sales_recruiter_user_id)
    )
    recruiter = result.scalars().first()
    return recruiter.email if recruiter else ""


async def get_handling_recruiter(db: AsyncSession, consultant) -> dict | None:
    """Resolve the recruiter actually handling this consultant, for the
    email signature's "Employer Details" block — distinct from
    get_sales_recruiter_email above, which only returns a bare email for
    CC purposes. Same two-step fallback already proven in email_queue.py's
    CC resolution:
      1. Active RecruiterConsultant assignment (the real roster mapping).
      2. Consultant.sales_recruiter_user_id (legacy/simple single-field
         assignment), only if no active roster mapping exists.
    Returns None if the consultant has no assigned recruiter either way —
    callers should omit the Employer Details block entirely in that case
    rather than show a blank one.
    """
    from models import User, RecruiterConsultant
    recruiter = None
    mapped = await db.execute(
        select(User)
        .join(RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id)
        .where(
            RecruiterConsultant.consultant_id == consultant.id,
            RecruiterConsultant.is_active == True,
        )
        .limit(1)
    )
    recruiter = mapped.scalars().first()
    if not recruiter and consultant.sales_recruiter_user_id:
        fallback = await db.execute(
            select(User).where(User.id == consultant.sales_recruiter_user_id)
        )
        recruiter = fallback.scalars().first()
    if not recruiter:
        return None
    return {
        "employer_name": recruiter.full_name or "",
        "employer_title": getattr(recruiter, "designation", None) or "Recruiter",
        "employer_email": recruiter.email or "",
        "employer_phone": getattr(recruiter, "mobile_number", None),
        # BUG FIX ("EXT +1 4693924030 EXT 107" in the signature): see
        # extract_extension_digits in email_template.py — recruiter.extension
        # is stored as "<base number> EXT <ext>", not a bare extension.
        "employer_extension": extract_extension_digits(getattr(recruiter, "extension", None)),
        "employer_telephone": extract_extension_base(getattr(recruiter, "extension", None)),
        "employer_linkedin_url": getattr(recruiter, "linkedin_url", None),
    }


# ONE switch for "recruiters see / act on ALL consultants (same as admin)".
# resume_router.py and main.py import it. False = assigned consultants only.
RECRUITER_CAN_TARGET_ANY_CONSULTANT = True


def employer_details_from_user(user) -> dict:
    """Same shape as get_handling_recruiter's result, built straight from a
    recruiter's own User row (used when the recruiter is the one sending)."""
    return {
        "employer_name": user.full_name or "",
        "employer_title": getattr(user, "designation", None)
        or ("Recruiter" if getattr(user, "role", None) == "RECRUITER" else None),
        "employer_email": user.email or "",
        "employer_phone": getattr(user, "mobile_number", None),
        "employer_extension": extract_extension_digits(getattr(user, "extension", None)),
        "employer_telephone": extract_extension_base(getattr(user, "extension", None)),
        "employer_linkedin_url": getattr(user, "linkedin_url", None),
    }


async def resolve_employer_details(db: AsyncSession, current_user, consultant) -> dict | None:
    """Who the signature's Employer Details card shows — always the recruiter
    who is CC'd by default:
      - RECRUITER sending  -> the sending recruiter
      - ADMIN sending      -> the consultant's assigned recruiter
      - CONSULTANT sending -> the consultant's assigned recruiter
    """
    if current_user.role == "RECRUITER":
        return employer_details_from_user(current_user)
    if consultant:
        return await get_handling_recruiter(db, consultant)
    return None


async def resolve_cc_employers(db: AsyncSession, cc_email: str, current_user, consultant) -> list:
    """Employer Details cards for the signature = the recruiters actually in
    the CC list, in CC order (whoever is CC'd is who is shown).
    
    When an ADMIN applies, CC automatically includes the admin + the assigned recruiter.
    Admin users should NOT be rendered as an Employer Details card in the signature,
    nor should multiple signatures be generated. Only authorized recruiters in CC
    (or the assigned recruiter fallback) are shown as Employer Details.
    If none is found, falls back to resolve_employer_details."""
    import re
    from sqlalchemy import func
    from models import User

    emails = []
    for part in re.split(r"[;,]", cc_email or ""):
        e = part.strip().lower()
        if e and e not in emails:
            emails.append(e)

    cards = []
    if emails:
        rows = (await db.execute(
            select(User).where(
                func.lower(User.email).in_(emails),
                User.role == "RECRUITER",
                User.is_authorized == True,
            )
        )).scalars().all()
        by_email = {(u.email or "").strip().lower(): u for u in rows}
        cards = [employer_details_from_user(by_email[e]) for e in emails if e in by_email]

    if not cards:
        default = await resolve_employer_details(db, current_user, consultant)
        if default:
            cards = [default]
    return cards


async def default_cc_for_sender(db: AsyncSession, current_user, consultant) -> str:
    """The CC list an application gets when nobody edited it:
      ADMIN      -> the admin + the consultant's assigned recruiter
      RECRUITER  -> the sending recruiter
      CONSULTANT -> the consultant's assigned recruiter (falls back to self)"""
    own = (current_user.email or "").strip()
    handling = None
    if consultant and current_user.role in ("ADMIN", "CONSULTANT"):
        h = await get_handling_recruiter(db, consultant)
        handling = ((h or {}).get("employer_email") or "").strip() or None
    if current_user.role == "ADMIN":
        return ",".join([e for e in (own, handling) if e])
    if current_user.role == "CONSULTANT":
        return handling or own
    return own