# phase_users_service.py
# ---------------------------------------------------------------------------
# Admin User Management — Service layer
# Business logic + audit logging via your existing Phase 8 audit_logs table.
# ---------------------------------------------------------------------------

import asyncio
import math
import re
from typing import Optional, List, Any

from fastapi import HTTPException
from sqlalchemy import select, func, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession

from models import User, Consultant, Application, Resume, ConsultantExperience, RecruiterConsultant
from phase_users_repository import (
    UserRepository, ConsultantRepository, RecruiterConsultantRepository,
)
from auth import get_password_hash
from phase8_audit_service import log_action
from phase_users_schema import (
    UserAdminRowDTO, PaginatedUsersDTO,
    CreateUserRequestDTO, EditUserRequestDTO,
    ConsultantAdminRowDTO, RecruiterRefDTO,
)


# ---------------------------------------------------------------------------
# Mapping helpers
# ---------------------------------------------------------------------------

def _user_to_dto(u: User, *, include_resume_info: bool = True) -> UserAdminRowDTO:
    return UserAdminRowDTO(
        id=str(u.id),
        full_name=u.full_name,
        email=u.email,
        role=u.role,
        status="Authorized" if u.is_authorized else "Unauthorized",
        is_authorized=u.is_authorized,
        created_at=u.created_at.isoformat() if u.created_at else "",
        updated_at=u.updated_at.isoformat() if u.updated_at else "",
        skills=u.skills if isinstance(u.skills, list) else None,
        experience_years=float(u.experience_years) if u.experience_years is not None else None,
        resume_info=u.resume_info if include_resume_info else None,
        mobile_number=u.mobile_number,
        extension=u.extension,
        linkedin_url=u.linkedin_url,
        designation=u.designation,
    )


def _gmail_status_of(is_active, send_ok, has_refresh) -> str:
    """Token row -> Gmail status. No row = NOT_CONNECTED (handled by caller)."""
    if not is_active:
        return "PAUSED"
    if not send_ok or not has_refresh:
        return "RECONNECT"
    return "CONNECTED"


async def _gmail_info_for_users(db: AsyncSession, users: List[User]) -> dict:
    """{user_id: {gmail_status, gmail_email, gmail_connected_at, gmail_updated_at}}
    for the CONSULTANT users given — ONE query for the whole page. Never
    loads the encrypted token text itself."""
    from models import ConsultantEmailToken as T
    ids = [u.id for u in users if u.role == "CONSULTANT"]
    if not ids:
        return {}
    out = {uid: {"gmail_status": "NOT_CONNECTED"} for uid in ids}
    try:
        rows = (await db.execute(
            select(
                Consultant.user_id, T.is_active, T.send_permission_granted,
                T.refresh_token_encrypted.isnot(None), T.email_address,
                T.created_at, T.updated_at,
            )
            .select_from(Consultant)
            .join(T, T.consultant_id == Consultant.id)
            .where(Consultant.user_id.in_(ids))
        )).all()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("[users] Gmail status lookup failed")
        return {}
    for uid, is_active, send_ok, has_refresh, email, created, updated in rows:
        out[uid] = {
            "gmail_status": _gmail_status_of(is_active, send_ok, has_refresh),
            "gmail_email": email,
            "gmail_connected_at": created.isoformat() if created else None,
            "gmail_updated_at": updated.isoformat() if updated else None,
        }
    return out


def _with_gmail(dto: UserAdminRowDTO, info: dict) -> UserAdminRowDTO:
    if info:
        for k, v in info.items():
            setattr(dto, k, v)
    return dto


def _matching_snapshot(c: Optional[Consultant]):
    """The consultant fields the matching engine reads. A re-match only runs
    when one of these actually changed (not for phone / LinkedIn / education)."""
    if c is None:
        return None
    return (
        c.primary_skills, c.work_authorization, tuple(c.preferred_employment_types or []),
        c.preferred_roles, c.preferred_locations, c.current_location,
        float(c.total_experience_years) if c.total_experience_years is not None else None,
        c.status,
    )


def _after_consultant_save(consultant_id: int, rematch: bool = False) -> None:
    """PERF: base resume rebuild (and optional rematch) run in the background
    after commit — the save replies immediately. Never fails the save."""
    try:
        from phase3 import _trigger_base_resume_sync, _trigger_consultant_rematch
        _trigger_base_resume_sync(consultant_id)
        if rematch:
            _trigger_consultant_rematch(consultant_id)
    except Exception:
        # Still never fails the save (it is already committed) -- but no longer
        # silent: a failure here means the base resume sync was NOT queued.
        import logging
        logging.getLogger(__name__).exception(
            "Could not queue background post-save tasks for consultant_id=%s",
            consultant_id,
        )


async def _consultant_to_dto(db: AsyncSession, c: Consultant) -> ConsultantAdminRowDTO:
    # Local import avoids a circular import at module load (phase3.py is
    # the module that owns preferred_locations normalization).
    from phase3 import normalize_preferred_locations_or_none
    recruiters = await ConsultantRepository.get_assigned_recruiters(db, c.id)

    exp_count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == c.id)
    )
    experience_count = exp_count_result.scalar_one()

    completeness = 0
    if (c.primary_skills or "").strip():
        completeness += 25  # Skills
    if experience_count > 0:
        completeness += 25  # Experience
    if c.preferred_employment_types:
        completeness += 20  # Employment type
    if (c.work_authorization or "").strip():
        completeness += 15  # Work auth
    if len((c.current_location or "").strip()) >= 2:
        completeness += 10  # Location

    # BUG FIX: last_login_at / total_applications_sent / total_resumes_generated
    # were previously not returned by this endpoint at all — the frontend
    # hardcoded null/0 for all three with a comment noting the backend gap.
    # Computed here from real data: User.last_login_at (now tracked at
    # login — see main.py), Application rows with status="SENT", and
    # Resume rows for this consultant's linked user account.
    last_login_at = None
    total_applications_sent = 0
    total_resumes_generated = 0
    # Feeds the admin "Resume Info (JSON)" editor — same underlying field
    # AddEditUserDrawer.tsx already edits from the Users page, now also
    # editable directly from the consultant-specific admin screens.
    resume_info = None

    if c.user_id:
        user_result = await db.execute(
            select(User.last_login_at, User.resume_info).where(User.id == c.user_id)
        )
        user_row = user_result.first()
        if user_row:
            last_login_at, resume_info = user_row

        resumes_result = await db.execute(
            select(func.count()).select_from(Resume).where(
                Resume.user_id == c.user_id,
                Resume.deleted_at.is_(None),
                Resume.status.notin_(("ai_queued", "ai_running", "ai_failed")),
            )  # pylint: disable=not-callable  # pyright: ignore[reportOptionalCall, reportCallIssue]
        )
        total_resumes_generated = resumes_result.scalar_one() or 0

    apps_result = await db.execute(
        select(func.count()).select_from(Application).where(  # pylint: disable=not-callable  # pyright: ignore[reportOptionalCall, reportCallIssue]
            Application.consultant_id == c.id, Application.status == "SENT"
        )
    )
    total_applications_sent = apps_result.scalar_one() or 0

    # Professional Summary (5 pts) lives in the linked user's resume_info, so it
    # is added here once resume_info has been fetched (Skills is now 25).
    from phase3 import has_professional_summary
    if has_professional_summary(resume_info):
        completeness += 5  # Professional Summary

    # BUG FIX: c.ats_score is a Consultant column that is never written
    # anywhere in the codebase, so it was permanently stuck at its default
    # of 0 — every "ATS Score" shown from this endpoint (admin consultants
    # table / user detail page) was 0. Same fix as phase3.py's
    # _consultant_to_profile_response: use the most recent generated
    # resume's real ATS score instead.
    latest_ats_score = None
    if c.user_id:
        latest_resume_result = await db.execute(
            select(Resume.ats_score)
            .where(
                Resume.user_id == c.user_id,
                Resume.deleted_at.is_(None),
                Resume.ats_score.isnot(None),
            )
            .order_by(Resume.created_at.desc())
            .limit(1)
        )
        latest_ats_score = latest_resume_result.scalar_one_or_none()

    return ConsultantAdminRowDTO(
        id=str(c.id),
        user_id=str(c.user_id) if c.user_id else "",
        name=c.full_name or "",
        email=c.email or "",
        status=c.status,
        primary_skills=c.primary_skills,
        work_authorization=c.work_authorization,
        preferred_employment_types=c.preferred_employment_types or [],
        gmail_connected=c.gmail_connected,
        assigned_recruiters=[
            RecruiterRefDTO(id=str(r.id), name=r.full_name, email=r.email) for r in recruiters
        ],
        created_at=c.created_at.isoformat() if c.created_at else "",
        phone=c.phone,
        sales_recruiter_user_id=str(c.sales_recruiter_user_id) if c.sales_recruiter_user_id else None,
        current_location=c.current_location,
        preferred_locations=normalize_preferred_locations_or_none(c.preferred_locations),
        availability_status=c.availability_status,
        total_experience_years=float(c.total_experience_years) if c.total_experience_years is not None else None,
        preferred_roles=c.preferred_roles,
        ats_score=float(latest_ats_score) if latest_ats_score is not None else None,
        # BUG FIX ("admin shows no education / different LinkedIn than the
        # consultant's own profile"): this used to read ONLY the Consultant
        # columns, with no fallback — but consultants who saved their
        # LinkedIn/education before those columns existed (or whose data
        # otherwise never got backfilled onto them) still have their real
        # data sitting in User.resume_info, which is exactly what the
        # consultant-facing profile endpoint (phase3.py
        # _consultant_to_profile_response) already falls back to. Admin
        # was missing that same fallback, so the two screens disagreed for
        # any consultant whose data predates the column. Both screens now
        # use identical fallback logic; both write paths still write the
        # real column going forward, so this only matters for old rows.
        linkedin_url=c.linkedin_url if c.linkedin_url is not None else (resume_info or {}).get("linkedin"),
        education=c.education if c.education is not None else ((resume_info or {}).get("education") or []),
        # BUG FIX (the actual "Resume Info JSON is missing" cause): this
        # fetched User.resume_info into the local `resume_info` variable
        # above purely for the linkedin_url/education fallback, but never
        # actually put it on the returned DTO — every admin screen that
        # reads a consultant (detail page, edit drawers) got resume_info:
        # null back regardless of what was really saved in the database.
        # Any consultant whose JSON editor "used to work" and now shows
        # blank was hitting exactly this — the data was never lost, this
        # endpoint just never sent it.
        resume_info=resume_info,
        last_login_at=last_login_at.isoformat() if last_login_at else None,
        total_applications_sent=total_applications_sent,
        total_resumes_generated=total_resumes_generated,
        completeness_pct=completeness,
    )


async def _consultants_to_dtos_bulk(db: AsyncSession, consultants: List[Consultant]) -> List[ConsultantAdminRowDTO]:
    # Local import avoids a circular import at module load (phase3.py is
    # the module that owns preferred_locations normalization).
    from phase3 import normalize_preferred_locations_or_none
    from phase3 import has_professional_summary
    """
    Batched version of _consultant_to_dto() for list endpoints.

    BUG FIX ("consultant profile not loading" / GET /api/v1/admin/consultants
    request stuck with zero response headers — never a 4xx/5xx, the browser
    just never got a response at all): _consultant_to_dto() does up to 6
    sequential DB queries per consultant (assigned recruiters, experience
    count, linked-user lookup, resume count, applications-sent count,
    latest ATS score). That's fine for looking up ONE consultant, but the
    list endpoint ran it in a plain per-item loop — with the repository's
    200-consultant cap, that's up to 1,200 sequential round trips for a
    single page load. As the consultant roster grew over the course of
    normal use, this endpoint got slower and slower until it finally
    exceeded the request timeout entirely, which looks exactly like a
    missing/deleted consultant profile from the frontend's point of view
    (the request just never completes, so the UI's "not found" fallback
    fires) even though nothing was actually deleted.

    Every one of those lookups is batched here into ONE query total,
    regardless of how many consultants are being rendered — the query
    count for this function is now fixed (6 queries), not O(N).
    """
    if not consultants:
        return []

    cons_ids = [c.id for c in consultants]
    user_ids = [c.user_id for c in consultants if c.user_id]

    # 1. Assigned recruiters for ALL consultants in one query.
    recruiters_by_cons: dict[int, list[User]] = {cid: [] for cid in cons_ids}
    rec_rows = (await db.execute(
        select(RecruiterConsultant.consultant_id, User)
        .join(User, User.id == RecruiterConsultant.recruiter_id)
        .where(
            RecruiterConsultant.consultant_id.in_(cons_ids),
            RecruiterConsultant.is_active == True,
        )
    )).all()
    for cid, user in rec_rows:
        recruiters_by_cons.setdefault(cid, []).append(user)

    # 2. Experience row counts for ALL consultants in one grouped query.
    exp_rows = (await db.execute(
        select(ConsultantExperience.consultant_id, func.count())
        .where(ConsultantExperience.consultant_id.in_(cons_ids))
        .group_by(ConsultantExperience.consultant_id)
    )).all()
    exp_counts: dict[int, int] = {cid: cnt for cid, cnt in exp_rows}

    # 3. Linked user's last_login_at + resume_info for ALL consultants in one query.
    user_info: dict[int, tuple] = {}
    if user_ids:
        user_rows = (await db.execute(
            select(User.id, User.last_login_at, User.resume_info).where(User.id.in_(user_ids))
        )).all()
        user_info = {uid: (last_login, resume_info) for uid, last_login, resume_info in user_rows}

    # 4. Resume counts per user_id in one grouped query.
    resume_counts: dict[int, int] = {}
    if user_ids:
        resume_rows = (await db.execute(
            select(Resume.user_id, func.count())
            .where(
                Resume.user_id.in_(user_ids),
                Resume.deleted_at.is_(None),
                # AI tailoring jobs (queued/running/failed) aren't resumes yet.
                Resume.status.notin_(("ai_queued", "ai_running", "ai_failed")),
            )
            .group_by(Resume.user_id)
        )).all()
        resume_counts = {uid: cnt for uid, cnt in resume_rows}

    # 5. Applications-sent counts per consultant_id in one grouped query.
    apps_rows = (await db.execute(
        select(Application.consultant_id, func.count())
        .where(Application.consultant_id.in_(cons_ids), Application.status == "SENT")
        .group_by(Application.consultant_id)
    )).all()
    apps_counts: dict[int, int] = {cid: cnt for cid, cnt in apps_rows}

    # 6. Latest non-null ATS score per user_id — fetch every scored resume
    # for these users ordered newest-first, then keep only the first
    # (most recent) one per user_id in Python. Bounded by however many
    # scored resumes these consultants actually have, not by N x M.
    latest_ats: dict[int, float] = {}
    if user_ids:
        ats_rows = (await db.execute(
            select(Resume.user_id, Resume.ats_score, Resume.created_at)
            .where(
                Resume.user_id.in_(user_ids),
                Resume.deleted_at.is_(None),
                Resume.ats_score.isnot(None),
            )
            .order_by(Resume.created_at.desc())
        )).all()
        for uid, score, _created in ats_rows:
            if uid not in latest_ats:
                latest_ats[uid] = score

    results: List[ConsultantAdminRowDTO] = []
    for c in consultants:
        recruiters = recruiters_by_cons.get(c.id, [])
        experience_count = exp_counts.get(c.id, 0)
        last_login_at, resume_info = user_info.get(c.user_id, (None, None)) if c.user_id else (None, None)
        total_resumes_generated = resume_counts.get(c.user_id, 0) if c.user_id else 0
        total_applications_sent = apps_counts.get(c.id, 0)
        latest_ats_score = latest_ats.get(c.user_id) if c.user_id else None

        completeness = 0
        if (c.primary_skills or "").strip():
            completeness += 25
        if has_professional_summary(resume_info):
            completeness += 5
        if experience_count > 0:
            completeness += 25
        if c.preferred_employment_types:
            completeness += 20
        if (c.work_authorization or "").strip():
            completeness += 15
        if len((c.current_location or "").strip()) >= 2:
            completeness += 10

        results.append(ConsultantAdminRowDTO(
            id=str(c.id),
            user_id=str(c.user_id) if c.user_id else "",
            name=c.full_name or "",
            email=c.email or "",
            status=c.status,
            primary_skills=c.primary_skills,
            work_authorization=c.work_authorization,
            preferred_employment_types=c.preferred_employment_types or [],
            gmail_connected=c.gmail_connected,
            assigned_recruiters=[
                RecruiterRefDTO(id=str(r.id), name=r.full_name, email=r.email) for r in recruiters
            ],
            created_at=c.created_at.isoformat() if c.created_at else "",
            phone=c.phone,
            sales_recruiter_user_id=str(c.sales_recruiter_user_id) if c.sales_recruiter_user_id else None,
            current_location=c.current_location,
            preferred_locations=normalize_preferred_locations_or_none(c.preferred_locations),
            availability_status=c.availability_status,
            total_experience_years=float(c.total_experience_years) if c.total_experience_years is not None else None,
                preferred_roles=c.preferred_roles,
            ats_score=float(latest_ats_score) if latest_ats_score is not None else None,
            linkedin_url=c.linkedin_url if c.linkedin_url is not None else (resume_info or {}).get("linkedin"),
            education=c.education or (resume_info or {}).get("education") or [],
            # Same fix as _consultant_to_dto above — was fetched for the
            # fallback logic on the two lines above but never actually
            # returned on the DTO, so the Consultants list / any screen
            # backed by this bulk fetch always saw resume_info: null.
            resume_info=resume_info,
            last_login_at=last_login_at.isoformat() if last_login_at else None,
            total_applications_sent=total_applications_sent,
            total_resumes_generated=total_resumes_generated,
            completeness_pct=completeness,
        ))
    return results


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------

class UserService:

    @staticmethod
    async def user_counts(
        db: AsyncSession, *, search: Optional[str], role: Optional[str], status: Optional[str],
        gmail_status: Optional[List[str]] = None,
    ) -> dict:
        """PERF: every tab + status count for User Management in 2 small
        GROUP BY queries (was 7 separate list requests). Same filters as
        UserRepository.list_paginated: role tabs follow search + status,
        status options follow search + role."""
        search_filter = None
        if search:
            kw = f"%{search.lower()}%"
            search_filter = or_(func.lower(User.full_name).like(kw), func.lower(User.email).like(kw))

        from phase_users_repository import gmail_status_filter
        gmail_filter = gmail_status_filter(gmail_status)
        if gmail_filter is not None:
            search_filter = and_(search_filter, gmail_filter) if search_filter is not None else gmail_filter

        role_filters = [f for f in (search_filter,) if f is not None]
        if status:
            role_filters.append(User.is_authorized == (status == "Active"))
        role_rows = (await db.execute(
            select(User.role, func.count()).where(and_(*role_filters) if role_filters else True).group_by(User.role)
        )).all()
        roles = {"": 0, "ADMIN": 0, "RECRUITER": 0, "CONSULTANT": 0}
        for r, n in role_rows:
            roles[""] += n
            if r in roles:
                roles[r] = n

        status_filters = [f for f in (search_filter,) if f is not None]
        if role:
            status_filters.append(User.role == role)
        status_rows = (await db.execute(
            select(User.is_authorized, func.count()).where(and_(*status_filters) if status_filters else True).group_by(User.is_authorized)
        )).all()
        statuses = {"": 0, "Active": 0, "Inactive": 0}
        for authorized, n in status_rows:
            statuses[""] += n
            statuses["Active" if authorized else "Inactive"] += n

        return {"roles": roles, "statuses": statuses}

    @staticmethod
    async def list_users(
        db: AsyncSession,
        *, page: int, page_size: int, sort_by: str, sort_dir: str,
        search: Optional[str], role: Optional[str], status: Optional[str],
        include_resume_info: bool = False,
        gmail_status: Optional[List[str]] = None,
    ) -> PaginatedUsersDTO:
        rows, total = await UserRepository.list_paginated(
            db, page=page, page_size=page_size, sort_by=sort_by, sort_dir=sort_dir,
            search=search, role=role, status=status, gmail_status=gmail_status,
        )
        gmail = await _gmail_info_for_users(db, rows)
        return PaginatedUsersDTO(
            data=[_with_gmail(_user_to_dto(u, include_resume_info=include_resume_info), gmail.get(u.id)) for u in rows],
            total=total, page=page, page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 1,
        )

    @staticmethod
    async def get_user(db: AsyncSession, user_id: int) -> UserAdminRowDTO:
        user = await UserRepository.get_by_id(db, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        gmail = await _gmail_info_for_users(db, [user])
        return _with_gmail(_user_to_dto(user), gmail.get(user.id))

    @staticmethod
    async def create_user(
        db: AsyncSession, req: CreateUserRequestDTO, *, admin_id: str,
    ) -> UserAdminRowDTO:
        existing = await UserRepository.get_by_email(db, req.email)
        if existing:
            raise HTTPException(status_code=409, detail="A user with this email already exists.")

        user = User(
            full_name=req.full_name.strip(),
            email=req.email,
            role=req.role,
            # PERF: bcrypt hashing runs in a worker thread (see auth.py / login).
            password_hash=(await asyncio.to_thread(get_password_hash, req.password)) if req.password else None,
            is_authorized=True,
            experience_years=req.experience_years,
            resume_info=req.resume_info,
            mobile_number=req.mobile_number,
            extension=req.extension,
            linkedin_url=req.linkedin_url,
            designation=req.designation,
        )
        user = await UserRepository.create(db, user)

        # AUTO CREATE consultant profile when role is CONSULTANT
        if req.role == "CONSULTANT":
            from models import Consultant
            consultant = Consultant(
                user_id=user.id,
                full_name=user.full_name,
                email=user.email,
                status="ACTIVE",
                gmail_connected=False,
                ats_score=0,
                preferred_employment_types=[],
            )
            db.add(consultant)
            await db.flush()

        await log_action(
            db, "USER_CREATED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="User", entity_id=str(user.id),
            metadata={"email": user.email, "role": user.role},
        )
        await db.commit()
        return _user_to_dto(user)

    @staticmethod
    async def update_user(
        db: AsyncSession, user_id: int, req: EditUserRequestDTO, *, admin_id: str,
    ) -> UserAdminRowDTO:
        user = await UserRepository.get_by_id(db, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if req.email.lower() != user.email.lower():
            existing = await UserRepository.get_by_email(db, req.email)
            if existing and existing.id != user.id:
                raise HTTPException(status_code=409, detail="A user with this email already exists.")

        before = {"full_name": user.full_name, "email": user.email, "role": user.role, "is_authorized": user.is_authorized}

        user.full_name = req.full_name.strip()
        user.email = req.email
        user.role = req.role
        user.is_authorized = req.is_authorized
        if req.skills is not None:
            user.skills = req.skills
        if req.experience_years is not None:
            user.experience_years = req.experience_years
        if req.resume_info is not None:
            user.resume_info = req.resume_info
        if req.mobile_number is not None:
            user.mobile_number = req.mobile_number
        if req.extension is not None:
            user.extension = req.extension
        if req.linkedin_url is not None:
            user.linkedin_url = req.linkedin_url
        if req.designation is not None:
            user.designation = req.designation
        user = await UserRepository.update(db, user)

        _bg_consultant_id = None
        _bg_rematch = False
        # Apply consultant-only fields if this user has a linked consultant profile
        if req.role == "CONSULTANT":
            consultant = await ConsultantRepository.get_by_user_id(db, user.id)
            _match_before = _matching_snapshot(consultant)
            # BUG FIX: this only ever UPDATED an existing Consultant row —
            # if someone's role was CHANGED to CONSULTANT (as opposed to
            # being created as one from the start, which already
            # auto-creates this row above in create_user), no Consultant
            # row exists yet, so this whole block silently did nothing.
            # Their next visit to "My Profile" hit a 404 with no
            # explanation. Mirrors create_user's own auto-create logic
            # exactly, so both paths behave consistently.
            if not consultant:
                from models import Consultant
                consultant = Consultant(
                    user_id=user.id,
                    full_name=user.full_name,
                    email=user.email,
                    status="ACTIVE",
                    gmail_connected=False,
                    ats_score=0,
                    preferred_employment_types=[],
                )
                db.add(consultant)
                await db.flush()
            if req.work_authorization is not None:
                consultant.work_authorization = req.work_authorization
            if req.preferred_employment_types is not None:
                consultant.preferred_employment_types = req.preferred_employment_types
            if req.primary_skills is not None:
                consultant.primary_skills = req.primary_skills
            # FIX: Users-page Resume Info JSON must reach the real columns too.
            if req.resume_info is not None:
                _sync_resume_info_to_columns(
                    consultant, req.resume_info,
                    {"full_name"} | ({"primary_skills"} if req.primary_skills is not None else set()),
                )
            consultant.full_name = user.full_name
            consultant.email = user.email
            # FIX: keep resume_info name/email in step with admin name/email edit.
            _info = dict(user.resume_info or {})
            if _info.get("full_name") != user.full_name or _info.get("email") != user.email:
                _info["full_name"] = user.full_name
                _info["email"] = user.email
                user.resume_info = _info
            # BUG FIX ("toggle Authorize/Unauthorize in User Management
            # doesn't stick — Consultants list still shows the old
            # status"): user.is_authorized was updated above, but
            # consultant.status (the field the Consultants admin table
            # and ConsultantDetailPage actually read) was never kept in
            # sync, so the two screens silently disagreed after every
            # toggle. Mirror it here the same way deactivate/activate
            # already do for the Consultants page's own toggle.
            # FIX: name/email edit reset BENCH / ON_PROJECT to ACTIVE.
            # BE-13: give back the status held before deactivation.
            from auth import remember_status_before_inactive, status_on_reactivation
            if not req.is_authorized:
                await remember_status_before_inactive(db, consultant)
                consultant.status = "INACTIVE"
            else:
                consultant.status = await status_on_reactivation(db, consultant)
            await ConsultantRepository.update(db, consultant)
            # PERF: base resume rebuild + re-match moved to the background after commit.
            _bg_consultant_id = consultant.id
            _bg_rematch = _matching_snapshot(consultant) != _match_before
            if req.recruiter_id:
                rid = int(req.recruiter_id)
                already = await RecruiterConsultantRepository.exists(db, rid, consultant.id)
                if not already:
                    await RecruiterConsultantRepository.assign(db, rid, consultant.id)

        await log_action(
            db, "USER_UPDATED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="User", entity_id=str(user.id),
            metadata={"before": before, "after": {
                "full_name": user.full_name, "email": user.email,
                "role": user.role, "is_authorized": user.is_authorized,
            }},
        )
        await db.commit()
        # BUG FIX ("Failed to update user" toast although the edit WAS saved):
        # the commit's flush runs an UPDATE whose updated_at is set by the
        # database (onupdate=func.now()), which expires that attribute on
        # `user`. _user_to_dto then read it lazily outside the async greenlet
        # -> MissingGreenlet -> 500, even though the data was already saved.
        # Reload the row here, inside the async session, before building the DTO.
        await db.refresh(user)
        if _bg_consultant_id is not None:
            _after_consultant_save(_bg_consultant_id, _bg_rematch)
        return _user_to_dto(user)

    @staticmethod
    async def delete_user(db: AsyncSession, user_id: int, *, admin_id: str) -> None:
        user = await UserRepository.get_by_id(db, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        await UserRepository.soft_delete(db, user)
        consultant = await ConsultantRepository.get_by_user_id(db, user.id)
        if consultant is not None and consultant.status != "INACTIVE":
            from auth import remember_status_before_inactive
            await remember_status_before_inactive(db, consultant)  # BE-13
            consultant.status = "INACTIVE"

        await log_action(
            db, "USER_DELETED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="User", entity_id=str(user.id),
            metadata={"email": user.email, "role": user.role},
        )
        await db.commit()

    @staticmethod
    async def update_status(
        db: AsyncSession, user_id: int, status_value: str, *, admin_id: str,
    ) -> tuple[str, str]:
        user = await UserRepository.get_by_id(db, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        old_status = "Authorized" if user.is_authorized else "Unauthorized"
        user.is_authorized = (status_value == "ACTIVE" or status_value == "AUTHORIZED")
        user = await UserRepository.update(db, user)
        new_status = "Authorized" if user.is_authorized else "Unauthorized"

        # BUG FIX: same consultant.status desync as update_user() above —
        # the Authorize/Unauthorize dropdown action (User Management's
        # "three dot" menu) only ever flipped user.is_authorized and
        # never touched the linked Consultant row, so the Consultants
        # page kept showing the pre-toggle status.
        if user.role == "CONSULTANT":
            consultant = await ConsultantRepository.get_by_user_id(db, user.id)
            if consultant:
                # BE-13: don't turn BENCH / ON_PROJECT into ACTIVE.
                from auth import remember_status_before_inactive, status_on_reactivation
                if user.is_authorized:
                    consultant.status = await status_on_reactivation(db, consultant)
                else:
                    await remember_status_before_inactive(db, consultant)
                    consultant.status = "INACTIVE"
                await ConsultantRepository.update(db, consultant)

        await log_action(
            db, "USER_STATUS_CHANGED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="User", entity_id=str(user.id),
            metadata={"old_status": old_status, "new_status": status_value},
        )
        await db.commit()
        return str(user.id), new_status

    @staticmethod
    async def deactivate(db: AsyncSession, user_id: int, *, admin_id: str) -> tuple[str, str]:
        return await UserService.update_status(db, user_id, "INACTIVE", admin_id=admin_id)

    @staticmethod
    async def activate(db: AsyncSession, user_id: int, *, admin_id: str) -> tuple[str, str]:
        return await UserService.update_status(db, user_id, "ACTIVE", admin_id=admin_id)


# ---------------------------------------------------------------------------
# Consultant assignment
# ---------------------------------------------------------------------------

# Sentinel distinguishing "resume_info wasn't in the request body at all"
# from "resume_info was explicitly sent as null to clear it" — see the
# BUG FIX note in update_consultant() below. Plain `None` can't carry that
# distinction because it's also the value being cleared TO.
RESUME_INFO_NOT_PROVIDED = object()

_LABEL_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 /]{1,30}:\s*(.+)$")


def _split_categorized_segment(segment: str) -> List[str]:
    """Python port of SkillChipEditor.tsx's splitCategorized() — same
    format, same parsing, so resume_info['skills'] shows the same clean
    names the chip editor does rather than drifting from a different
    parser. See that file for the full rationale."""
    out: List[str] = []
    for i, piece in enumerate(p.strip() for p in segment.split(",")):
        if not piece:
            continue
        if i == 0:
            m = _LABEL_PREFIX_RE.match(piece)
            if m:
                piece = m.group(1).strip()
        piece = piece.lstrip("(").rstrip(")").strip()
        if piece:
            out.append(piece)
    return out


def _sync_resume_info_to_columns(
    consultant: Consultant, info: Any, skip: set, linked_user: Optional[User] = None,
) -> None:
    """FIX: Resume Info JSON edits never reached the real Consultant columns
    (what My Profile + admin field rows read). Push valid, changed values back.
    Fields sent explicitly in the same request (skip) win. Email never synced."""
    if not isinstance(info, dict):
        return

    def _text(key: str) -> Optional[str]:
        v = info.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    name = _text("full_name")
    if "full_name" not in skip and name and name != consultant.full_name:
        consultant.full_name = name
        if linked_user is not None:
            linked_user.full_name = name

    for key, attr in (("phone", "phone"), ("location", "current_location"), ("linkedin", "linkedin_url")):
        v = _text(key)
        if attr not in skip and v and v != getattr(consultant, attr):
            setattr(consultant, attr, v)

    if "total_experience_years" not in skip and "years_experience" in info:
        try:
            yrs = float(info["years_experience"])
        except (TypeError, ValueError):
            yrs = None
        if yrs is not None and 0 <= yrs <= 60:
            consultant.total_experience_years = yrs

    if "primary_skills" not in skip and "skills" in info:
        skills = info["skills"]
        if isinstance(skills, str):
            skills = skills.split(",")
        if isinstance(skills, list):
            cleaned = [str(s).strip() for s in skills if isinstance(s, (str, int, float)) and str(s).strip()]
            current = [s.lower() for s in _skills_to_list(consultant.primary_skills or "")]
            # Only rewrite when really changed — keeps categorized "Cat: a ‖ ..." format.
            if cleaned and [s.lower() for s in cleaned] != current:
                consultant.primary_skills = ", ".join(cleaned)

    if "education" not in skip and isinstance(info.get("education"), list):
        edu = [
            {
                "degree": str(e.get("degree") or "").strip(),
                "institution": str(e.get("institution") or "").strip(),
                "year": str(e.get("year") or "").strip(),
                "details": e.get("details"),
            }
            for e in info["education"] if isinstance(e, dict)
        ]
        edu = [e for e in edu if e["degree"] or e["institution"]]
        if edu:
            consultant.education = edu


def _skills_to_list(value: Optional[str]) -> List[str]:
    """Same categorized-format parsing as the frontend chip editor
    (‖/| category separators, leftover 'Label:' prefixes, stray
    parentheses), case-insensitively deduped."""
    if not value or not value.strip():
        return []
    raw: List[str] = []
    for segment in re.split(r"[‖|]", value):
        raw.extend(_split_categorized_segment(segment))
    seen = set()
    deduped: List[str] = []
    for item in raw:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


class ConsultantAssignmentService:

    @staticmethod
    async def list_consultants(
        db: AsyncSession,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[ConsultantAdminRowDTO]:
        consultants = await ConsultantRepository.list_all(db, limit=limit, offset=offset)
        return await _consultants_to_dtos_bulk(db, consultants)

    @staticmethod
    async def get_consultant_by_user(db: AsyncSession, user_id: int) -> ConsultantAdminRowDTO:
        """PERF: one consultant by its login user id — the Edit User drawer and
        user detail page used to download the whole consultant list for this."""
        consultant = await ConsultantRepository.get_by_user_id(db, user_id)
        if not consultant:
            # Same fallback the old frontend lookup had: match by the user's email.
            user = await UserRepository.get_by_id(db, user_id)
            if user and user.email:
                consultant = (await db.execute(
                    select(Consultant).where(func.lower(Consultant.email) == user.email.lower())
                )).scalars().first()
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found")
        return await _consultant_to_dto(db, consultant)

    @staticmethod
    async def get_consultant(db: AsyncSession, consultant_id: int) -> ConsultantAdminRowDTO:
        consultant = await ConsultantRepository.get_by_id(db, consultant_id)
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found")
        return await _consultant_to_dto(db, consultant)

    @staticmethod
    async def update_consultant(
        db: AsyncSession, consultant_id: int,
        primary_skills: Optional[str], availability_status: Optional[str],
        status: Optional[str], *, admin_id: str,
        work_authorization: Optional[str] = None,
        preferred_employment_types: Optional[list] = None,
        phone: Optional[str] = None,
        current_location: Optional[str] = None,
        preferred_locations: Optional[str] = None,
        total_experience_years: Optional[float] = None,
        preferred_roles: Optional[str] = None,
        linkedin_url: Optional[str] = None,
        education: Optional[list] = None,
        resume_info: Any = RESUME_INFO_NOT_PROVIDED,
        resume_rich_text: Optional[str] = None,
    ) -> ConsultantAdminRowDTO:
        consultant = await ConsultantRepository.get_by_id(db, consultant_id)
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found")
        _match_before = _matching_snapshot(consultant)

        if primary_skills is not None:
            consultant.primary_skills = primary_skills
        if availability_status is not None:
            consultant.availability_status = availability_status
        if status is not None:
            if status == "INACTIVE":
                from auth import remember_status_before_inactive
                await remember_status_before_inactive(db, consultant)  # BE-13
            consultant.status = status
        if work_authorization is not None:
            consultant.work_authorization = work_authorization
        if preferred_employment_types is not None:
            consultant.preferred_employment_types = preferred_employment_types
        if phone is not None:
            consultant.phone = phone
        if current_location is not None:
            consultant.current_location = current_location
        if preferred_locations is not None:
            consultant.preferred_locations = preferred_locations
        if total_experience_years is not None:
            consultant.total_experience_years = total_experience_years
        if preferred_roles is not None:
            consultant.preferred_roles = preferred_roles
        if linkedin_url is not None:
            consultant.linkedin_url = linkedin_url
        if education is not None:
            consultant.education = education
        if resume_rich_text is not None:
            consultant.resume_rich_text = resume_rich_text

        # resume_info lives on User, not Consultant (see admin_create_consultant
        # and generate_resume() in resume_router.py, which both read/write it
        # there) — same field AddEditUserDrawer.tsx already edits from the
        # Users page, now also editable directly from this screen.
        # BUG FIX ("removing JSON doesn't save"): was `if resume_info is not
        # None` — indistinguishable from "field omitted from this request",
        # since None is also the value an explicit clear sends. Compare
        # against the sentinel instead, so an explicit null actually clears
        # it while a truly-omitted field still leaves it alone.
        if resume_info is not RESUME_INFO_NOT_PROVIDED and consultant.user_id:
            user_result = await db.execute(select(User).where(User.id == consultant.user_id))
            linked_user = user_result.scalars().first()
            if linked_user:
                linked_user.resume_info = resume_info
            explicit = {k for k, v in {
                "phone": phone, "current_location": current_location, "linkedin_url": linkedin_url,
                "total_experience_years": total_experience_years, "primary_skills": primary_skills,
                "education": education,
            }.items() if v is not None}
            _sync_resume_info_to_columns(consultant, resume_info, explicit, linked_user)

        # BUG FIX (resume_info JSON silently drifting out of sync): this
        # used to merge ONLY "skills" into the linked User's resume_info
        # when primary/secondary skills changed — every other field this
        # admin screen edits (education, phone, current_location,
        # linkedin_url, total_experience_years, preferred_roles) updated
        # the real Consultant column but never touched resume_info at
        # all, so the raw "Resume Info (JSON)" field kept showing stale
        # data (e.g. a newly-added Education row missing from the JSON)
        # until something else happened to trigger a resync. Merges
        # whichever of these fields actually changed in THIS request into
        # the linked User's EXISTING resume_info, leaving every other key
        # (summary, experience, etc.) untouched — same one-field-at-a-time
        # merge shape skills already used, just no longer skills-only.
        # FIX: was `elif` — a field sent together with resume_info in the
        # same request was never merged into the JSON.
        if consultant.user_id and (
            primary_skills is not None or education is not None
            or phone is not None or current_location is not None or linkedin_url is not None
            or total_experience_years is not None or preferred_roles is not None
        ):
            user_result = await db.execute(select(User).where(User.id == consultant.user_id))
            linked_user = user_result.scalars().first()
            if linked_user:
                existing_info = dict(linked_user.resume_info or {})
                if primary_skills is not None:
                    existing_info["skills"] = _skills_to_list(consultant.primary_skills or "")
                if education is not None:
                    existing_info["education"] = education
                if phone is not None:
                    existing_info["phone"] = phone
                if current_location is not None:
                    existing_info["location"] = current_location
                if linkedin_url is not None:
                    existing_info["linkedin"] = linkedin_url
                if total_experience_years is not None:
                    existing_info["years_experience"] = total_experience_years
                # FIX: don't overwrite the consultant's own "Target Title"
                # (My Profile reads it from resume_info["title"]) every time
                # admin edits Preferred Roles — only seed it when empty.
                if preferred_roles is not None and not (existing_info.get("title") or "").strip():
                    existing_info["title"] = preferred_roles
                linked_user.resume_info = existing_info

        # NOTE: sync_base_resume_text(db, consultant) used to also be
        # called here, before ConsultantRepository.update(). Removed —
        # it duplicated the identical call a few lines below (right before
        # commit), which was firing build_base_resume_content() twice and,
        # more importantly, launching the fire-and-forget background DOCX
        # regeneration task twice per admin save. Keeping only the later
        # call (post-refresh, right before commit/log_action) preserves
        # the original fix's intent with no duplicate work.
        consultant = await ConsultantRepository.update(db, consultant)

        # BUG FIX ("admin edit and consultant profile edit — both changes
        # saved in both screens"): consultant's OWN profile edits
        # (phase3.py) all call sync_base_resume_text after saving, which
        # rebuilds base_resume_content/base_resume_text from the just-
        # updated real columns — that's what keeps the consultant's own
        # "My Profile" > Base Resume card in sync with their edits. This
        # admin endpoint changes the exact same columns (phone, location,
        # skills, education, linkedin, etc.) but never called that sync at
        # all, so an admin's edit updated the Consultant row correctly but
        # left the consultant's Base Resume showing stale content until
        # the consultant happened to save their own profile again.
        # PERF: base resume rebuild moved to the background after commit
        # (see _after_consultant_save) — the save no longer waits on it.
        _rematch_needed = _matching_snapshot(consultant) != _match_before

        await log_action(
            db, "USER_UPDATED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="Consultant", entity_id=str(consultant.id),
            metadata={"type": "consultant_profile_update"},
        )
        await db.commit()

        # Admin edits re-run matching like the consultant's own profile save,
        # but only when a field the matching engine reads actually changed.
        _after_consultant_save(consultant.id, _rematch_needed)

        return await _consultant_to_dto(db, consultant)

    @staticmethod
    async def update_resume_rich_text(
        db: AsyncSession, consultant_id: int, resume_rich_text: Optional[str], *, admin_id: str
    ) -> ConsultantAdminRowDTO:
        consultant = await ConsultantRepository.get_by_id(db, consultant_id)
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found")

        consultant.resume_rich_text = resume_rich_text
        consultant = await ConsultantRepository.update(db, consultant)

        await log_action(
            db, "USER_UPDATED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="Consultant", entity_id=str(consultant.id),
            metadata={"type": "consultant_resume_rich_text_update"},
        )
        await db.commit()
        return await _consultant_to_dto(db, consultant)

    @staticmethod
    async def assign_consultant(
        db: AsyncSession, recruiter_user_id: int, consultant_id: int, *, admin_id: str,
    ) -> None:
        recruiter = await UserRepository.get_by_id(db, recruiter_user_id)
        if not recruiter or recruiter.role != "RECRUITER":
            raise HTTPException(status_code=404, detail="Recruiter not found")

        consultant = await ConsultantRepository.get_by_id(db, consultant_id)
        if not consultant:
            raise HTTPException(status_code=404, detail="Consultant not found")

        already = await RecruiterConsultantRepository.exists(db, recruiter_user_id, consultant_id)
        if already:
            raise HTTPException(status_code=409, detail="Consultant already assigned to this recruiter.")

        await RecruiterConsultantRepository.assign(db, recruiter_user_id, consultant_id)

        await log_action(
            db, "CONSULTANT_ASSIGNED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="Consultant", entity_id=str(consultant_id),
            metadata={"recruiter_id": str(recruiter_user_id)},
        )
        await db.commit()

    @staticmethod
    async def unassign_consultant(
        db: AsyncSession, recruiter_user_id: int, consultant_id: int, *, admin_id: str,
    ) -> None:
        await RecruiterConsultantRepository.unassign(db, recruiter_user_id, consultant_id)
        await log_action(
            db, "CONSULTANT_ASSIGNED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="Consultant", entity_id=str(consultant_id),
            metadata={"recruiter_id": str(recruiter_user_id), "action": "unassigned"},
        )
        await db.commit()

    @staticmethod
    async def replace_assignments(
        db: AsyncSession, recruiter_user_id: int, consultant_ids: List[int], *, admin_id: str,
    ) -> None:
        recruiter = await UserRepository.get_by_id(db, recruiter_user_id)
        if not recruiter or recruiter.role != "RECRUITER":
            raise HTTPException(status_code=404, detail="Recruiter not found")

        await RecruiterConsultantRepository.replace_for_recruiter(db, recruiter_user_id, consultant_ids)

        await log_action(
            db, "CONSULTANT_ASSIGNED",
            actor_user_id=admin_id, actor_name=admin_id, actor_role="ADMIN",
            entity_type="User", entity_id=str(recruiter_user_id),
            metadata={"consultant_ids": [str(c) for c in consultant_ids]},
        )
        await db.commit()