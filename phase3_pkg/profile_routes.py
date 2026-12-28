from __future__ import annotations

import asyncio
import io
import logging
import math
import re
import secrets
import string
import uuid
from collections import OrderedDict as _OrderedDict
from datetime import datetime, date
from pathlib import Path
from typing import List, Optional, Dict, Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status, BackgroundTasks
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from database import get_db, DATABASE_URL
from experience_order import (
    renumber_experiences_chronologically,
    sort_experiences_chronologically,
)
from models import (
    User,
    Consultant,
    RecruiterConsultant,
    ConsultantExperience,
    Application,
    Resume,
)
from auth import get_current_user
from s3_service import upload_file_to_s3
from contact_format import phone_for_storage, linkedin_for_storage
from list_normalize import dedupe_csv, dedupe_list

logger = logging.getLogger("phase3")
from .schemas import *
from .helpers import *

router = APIRouter()

@router.get("/api/consultant/profile/version", summary="Change marker for own profile")
async def get_own_profile_version(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "CONSULTANT")
    # PERF: one narrow query instead of loading the full Consultant row
    # (incl. large text columns) + 2 more queries on every version poll.
    version = await _profile_version_fast(db, Consultant.user_id == current_user.id)
    if version is None:
        raise HTTPException(status_code=404, detail="Consultant profile not found for this user")
    return {"version": version}


@router.get("/api/consultants/{consultant_id}/version", summary="Change marker for a consultant profile")
async def get_consultant_profile_version(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")
    if current_user.role == "RECRUITER":
        await _assert_recruiter_mapped(db, current_user.id, consultant_id)
    version = await _profile_version_fast(db, Consultant.id == consultant_id)
    if version is None:
        raise HTTPException(status_code=404, detail="Consultant not found")
    return {"version": version}


@router.get(
    "/api/consultant/profile",
    response_model=ProfileResponse,
    summary="Get own consultant profile",
)
async def get_own_profile(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CONSULTANT role only — returns their own profile."""
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == consultant.id)
    )
    exp_count = count_result.scalar_one()
    return await _consultant_to_profile_response(db, consultant, exp_count)


@router.put(
    "/api/consultant/profile",
    response_model=ProfileResponse,
    summary="Update own consultant profile",
)
async def update_own_profile(
    payload: ProfileUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CONSULTANT role only — updates their own profile."""
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    # BUG FIX ("switching quickly between Work Auth options sometimes
    # ends up on the wrong one"): see Consultant.last_profile_write_seq in
    # models.py. If this request's sequence number is older than the last
    # one this consultant's row actually committed, a later click's
    # request already won — applying this one now would silently revert
    # that newer value just because this slower request happened to
    # arrive last. Drop it and hand back the current (already-newer)
    # state instead of overwriting it.
    if (
        payload.clientWriteSeq is not None
        and consultant.last_profile_write_seq is not None
        and payload.clientWriteSeq <= consultant.last_profile_write_seq
    ):
        count_result = await db.execute(
            select(func.count()).where(ConsultantExperience.consultant_id == consultant.id)
        )
        exp_count = count_result.scalar_one()
        return await _consultant_to_profile_response(db, consultant, exp_count)

    old_rematch_snapshot = (
        consultant.primary_skills,
        consultant.work_authorization,
        tuple(consultant.preferred_employment_types or ()),
        tuple(consultant.preferred_roles or ()),
        tuple(consultant.preferred_locations or ()),
        consultant.total_experience_years,
        consultant.current_location,
        (current_user.resume_info or {}).get("title"),
    )

    consultant.full_name = payload.fullName
    consultant.current_location = payload.location
    consultant.phone = payload.phone
    consultant.work_authorization = payload.workAuth
    consultant.primary_skills = ", ".join(payload.primarySkills)
    # BUG FIX: this used to only stash linkedInUrl inside User.resume_info
    # (see below) — the admin screens (phase_users_service.py, phase3.py's
    # admin update_consultant) read/write the real Consultant.linkedin_url
    # column instead, so a consultant editing their own LinkedIn URL here
    # never showed up on the admin side. Write the real column too so both
    # directions stay in sync.
    consultant.linkedin_url = payload.linkedInUrl
    consultant.preferred_employment_types = _resolve_employment_types(
        consultant.preferred_employment_types, payload.employmentTypes
    )
    consultant.preferred_roles = payload.preferredRoles
    consultant.preferred_locations = payload.preferredLocations
    consultant.total_experience_years = payload.totalExperienceYears
    # Same fix as linkedin_url above: write the real Consultant.education
    # column (what admin now reads/edits) in addition to resume_info below
    # (kept for resume_validation.py's FIELD_CHECKS / resume generation).
    consultant.education = [e.model_dump() for e in payload.education]
    consultant.resume_rich_text = payload.resumeRichText

    # BUG FIX: this consultant self-service endpoint never wrote to
    # User.resume_info at all — the AI generation eligibility check
    # (resume_validation.py) only ever reads from there, so no amount of
    # filling in this form could ever clear the "Profile incomplete"
    # warning. Sync every field it checks for, using the exact keys
    # FIELD_CHECKS expects. linkedInUrl was ALSO previously accepted by
    # this endpoint's request body but never assigned anywhere — genuinely
    # discarded on every save until now.
    existing_info = dict(current_user.resume_info or {})
    existing_info.update({
        "full_name": payload.fullName,
        "email": current_user.email,
        "phone": payload.phone,
        "linkedin": payload.linkedInUrl,
        "location": payload.location,
        "title": payload.title,
        "summary": payload.summary,
        "years_experience": payload.totalExperienceYears,
        "skills": payload.primarySkills,
        "education": [e.model_dump() for e in payload.education],
    })
    current_user.resume_info = existing_info

    # Record this request as the newest committed write for the
    # out-of-order-write guard above, so any still-in-flight OLDER
    # request that lands after this one gets dropped instead of
    # reverting this value.
    if payload.clientWriteSeq is not None:
        consultant.last_profile_write_seq = payload.clientWriteSeq

    # Regenerate base_resume_text right away — matching_router.py and the
    # completeness check both read it, and neither should have to wait
    # for a manual visit to the Base Resume editor to see this save.
    # PERF FIX ("saving profile takes a long time"): pass existing_info
    # (the resume_info we just built above) straight through instead of
    # letting sync_base_resume_text re-query User.resume_info from the
    # DB — we already have it in memory, so that query was pure wasted
    # round-trip latency on every save.
    from resume_router import sync_base_resume_text
    await sync_base_resume_text(db, consultant, existing_info, background_tasks)

    await db.commit()
    await db.refresh(consultant)

    new_rematch_snapshot = (
        consultant.primary_skills,
        consultant.work_authorization,
        tuple(consultant.preferred_employment_types or ()),
        tuple(consultant.preferred_roles or ()),
        tuple(consultant.preferred_locations or ()),
        consultant.total_experience_years,
        consultant.current_location,
        payload.title,
    )
    if new_rematch_snapshot != old_rematch_snapshot:
        _trigger_consultant_rematch(consultant.id)

    count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == consultant.id)
    )
    exp_count = count_result.scalar_one()
    # PERF FIX: skip the S3 head_object round-trip on the save response
    # itself — see _consultant_to_profile_response's include_resume_size
    # note. A subsequent GET (page refresh, revisit) still returns the
    # real size.
    return await _consultant_to_profile_response(db, consultant, exp_count, include_resume_size=False)


@router.patch(
    "/api/consultant/profile",
    response_model=ProfileResponse,
    summary="Partially update own consultant profile (only fields sent are changed)",
)
async def patch_own_profile(
    payload: ProfilePatchRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CONSULTANT role only. Each profile card saves ONLY its own field(s),
    so a bad/legacy value in one field can never block saving another."""
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    sent = set(payload.model_fields_set) - {"clientWriteSeq"}
    if payload.clientWriteSeq is not None:
        for field in list(sent):
            key = (consultant.id, field)
            last = _PATCH_FIELD_SEQ.get(key)
            if last is not None and payload.clientWriteSeq <= last:
                sent.discard(field)  # a newer write to this same field already landed
            else:
                _PATCH_FIELD_SEQ[key] = payload.clientWriteSeq
                _PATCH_FIELD_SEQ.move_to_end(key)
                if len(_PATCH_FIELD_SEQ) > _PATCH_FIELD_SEQ_MAX:
                    _PATCH_FIELD_SEQ.popitem(last=False)

    if sent:
        _apply_profile_fields(consultant, payload, sent)

        info = dict(current_user.resume_info or {})
        info["email"] = current_user.email
        _merge_resume_info(info, payload, sent)
        current_user.resume_info = info

        from resume_router import sync_base_resume_text
        await sync_base_resume_text(db, consultant, info, background_tasks)

        await db.commit()
        await db.refresh(consultant)
        if sent & _REMATCH_FIELDS:
            _trigger_consultant_rematch(consultant.id)

    count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == consultant.id)
    )
    exp_count = count_result.scalar_one()
    return await _consultant_to_profile_response(db, consultant, exp_count, include_resume_size=False)


@router.get(
    "/api/consultants",
    response_model=ConsultantListResponse,
    summary="List consultants (admin sees all, recruiter sees assigned)",
)
async def list_consultants(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None, description="Consultant name OR any skill"),
    name_search: Optional[str] = Query(None),
    skill_search: Optional[str] = Query(None),
    gmail_status: Optional[str] = Query(None, description="connected | not_connected"),
    completeness: Optional[str] = Query(None, description="Comma-separated: complete (70+), partial (50-69), low (<50)"),
    completeness_min: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")
    from sqlalchemy import or_

    # Flat join with User (and RecruiterConsultant when recruiter) + COUNT(*) OVER()
    # eliminates the User subquery, the count subquery wrapper, and the extra User.resume_info query.
    query = (
        select(Consultant, User.resume_info, func.count().over().label("_total"))
        .outerjoin(User, User.id == Consultant.user_id)
    )

    if current_user.role == "RECRUITER":
        query = query.join(
            RecruiterConsultant,
            (RecruiterConsultant.consultant_id == Consultant.id)
            & (RecruiterConsultant.recruiter_id == current_user.id)
            & (RecruiterConsultant.is_active == True),
        )

    if status:
        if status not in Consultant.VALID_STATUSES:
            raise HTTPException(
                422,
                f"status must be one of {sorted(Consultant.VALID_STATUSES)}",
            )
        query = query.where(Consultant.status == status)
    else:
        query = query.where(
            Consultant.status == "ACTIVE",
            or_(
                Consultant.user_id.is_(None),
                User.is_authorized == True,
            ),
        )

    # Roster filters. autoescape: "%" and "_" typed by the user are plain text.
    filters_before = query
    if search and search.strip():
        term = search.strip().lower()
        query = query.where(or_(
            func.lower(Consultant.full_name).contains(term, autoescape=True),
            func.lower(Consultant.primary_skills).contains(term, autoescape=True),
        ))
    if name_search and name_search.strip():
        query = query.where(func.lower(Consultant.full_name).contains(name_search.strip().lower(), autoescape=True))
    if skill_search and skill_search.strip():
        query = query.where(func.lower(Consultant.primary_skills).contains(skill_search.strip().lower(), autoescape=True))
    if gmail_status:
        if gmail_status not in ("connected", "not_connected"):
            raise HTTPException(422, "gmail_status must be connected or not_connected")
        query = query.where(func.coalesce(Consultant.gmail_connected, False).is_(gmail_status == "connected"))
    buckets = {b.strip() for b in (completeness or "").split(",") if b.strip()}
    if not buckets <= {"complete", "partial", "low"}:
        raise HTTPException(422, "completeness must be complete, partial or low")
    if buckets or completeness_min is not None:
        # The percent depends on the summary text inside resume_info, so score
        # narrow rows with the shared profile_completeness_checks rules.
        exp_exists = (
            select(ConsultantExperience.id)
            .where(ConsultantExperience.consultant_id == Consultant.id)
            .exists()
        )
        score_rows = (await db.execute(query.with_only_columns(
            Consultant.id,
            Consultant.primary_skills,
            Consultant.preferred_employment_types,
            Consultant.work_authorization,
            Consultant.current_location,
            User.resume_info,
            exp_exists.label("has_experience"),
            maintain_column_froms=True,
        ))).all()

        def _keep(row) -> bool:
            pct = sum(w for _, w, ok in profile_completeness_checks(row, int(row.has_experience), row.resume_info) if ok)
            if buckets:
                return ("complete" if pct >= 70 else "partial" if pct >= 50 else "low") in buckets
            return pct >= completeness_min

        query = query.where(Consultant.id.in_([r.id for r in score_rows if _keep(r)]))
    is_filtered = query is not filters_before

    def _page_query(page_no: int):
        return (
            query
            .order_by(func.lower(Consultant.full_name).asc(), Consultant.id.asc())
            .offset((page_no - 1) * page_size)
            .limit(page_size)
        )

    page_rows = (await db.execute(_page_query(page))).all()

    if page_rows:
        total = int(page_rows[0][2] or 0)
    elif page > 1:
        count_q = query.with_only_columns(func.count(Consultant.id), maintain_column_froms=True).order_by(None)
        total = int((await db.execute(count_q)).scalar_one() or 0)
        if is_filtered:
            # A filter left fewer pages than the one asked for: show the last one.
            page = max(1, math.ceil(total / page_size))
            if total:
                page_rows = (await db.execute(_page_query(page))).all()
    else:
        total = 0

    rows = [r[0] for r in page_rows]
    user_resume_infos: Dict[int, Dict[str, Any]] = {
        r[0].user_id: (r[1] or {}) for r in page_rows if r[0].user_id is not None
    }

    exp_counts: Dict[int, int] = {}
    latest_ats_scores: Dict[int, Optional[float]] = {}
    active_app_counts: Dict[int, int] = {}

    if rows:
        cons_ids = [c.id for c in rows]
        user_ids = list({c.user_id for c in rows if c.user_id is not None})

        # Try reading from pre-defined database view v_consultant_directory_metrics in 1 round-trip
        _loaded_from_view = False
        if DATABASE_URL.startswith("postgresql"):
            try:
                from sqlalchemy import table as _sa_table, column as _sa_col
                _v_cdm = _sa_table(
                    "v_consultant_directory_metrics",
                    _sa_col("consultant_id"),
                    _sa_col("user_id"),
                    _sa_col("experience_count"),
                    _sa_col("active_application_count"),
                )
                v_rows = (await db.execute(
                    select(
                        _v_cdm.c.consultant_id,
                        _v_cdm.c.user_id,
                        _v_cdm.c.experience_count,
                        _v_cdm.c.active_application_count,
                    ).where(_v_cdm.c.consultant_id.in_(cons_ids))
                )).all()
                for cid, uid, exp_c, app_c in v_rows:
                    exp_counts[cid] = int(exp_c or 0)
                    active_app_counts[cid] = int(app_c or 0)
                # BE-7: the view's score still counts deleted resumes, so read
                # it here: score of each user's newest resume that is not deleted.
                if user_ids:
                    newest_sq = (
                        select(
                            Resume.user_id,
                            Resume.ats_score,
                            func.row_number().over(
                                partition_by=Resume.user_id,
                                order_by=Resume.created_at.desc(),
                            ).label("rn"),
                        )
                        .where(Resume.user_id.in_(user_ids), Resume.deleted_at.is_(None))
                        .subquery()
                    )
                    newest_rows = (await db.execute(
                        select(newest_sq.c.user_id, newest_sq.c.ats_score).where(newest_sq.c.rn == 1)
                    )).all()
                    latest_ats_scores = {uid: float(s) for uid, s in newest_rows if s is not None}
                _loaded_from_view = True
            except Exception:
                await db.rollback()

        if not _loaded_from_view:
            exp_rows = (await db.execute(
                select(ConsultantExperience.consultant_id, func.count())
                .where(ConsultantExperience.consultant_id.in_(cons_ids))
                .group_by(ConsultantExperience.consultant_id)
            )).all()
            exp_counts = {cons_id: cnt for cons_id, cnt in exp_rows}

            app_rows = (await db.execute(
                select(Application.consultant_id, func.count())
                .where(Application.consultant_id.in_(cons_ids), Application.status == "SENT")
                .group_by(Application.consultant_id)
            )).all()
            active_app_counts = {cons_id: cnt for cons_id, cnt in app_rows}

            if user_ids:
                rn = func.row_number().over(
                    partition_by=Resume.user_id,
                    order_by=Resume.created_at.desc(),
                ).label("rn")
                ranked_sq = (
                    select(Resume.user_id, Resume.ats_score, rn)
                    .where(Resume.user_id.in_(user_ids), Resume.ats_score.isnot(None), Resume.deleted_at.is_(None))
                    .subquery()
                )
                ats_rows = (await db.execute(
                    select(ranked_sq.c.user_id, ranked_sq.c.ats_score)
                    .where(ranked_sq.c.rn == 1)
                )).all()
                latest_ats_scores = {uid: float(score) for uid, score in ats_rows if score is not None}

    data = [
        await _consultant_to_profile_response(
            db,
            c,
            exp_counts.get(c.id, 0),
            include_resume_size=False,
            preloaded_resume_info=user_resume_infos.get(c.user_id, {}) if c.user_id else {},
            preloaded_ats_score=latest_ats_scores.get(c.user_id) if c.user_id else None,
            has_preloaded_ats=True,
            preloaded_active_apps_count=active_app_counts.get(c.id, 0),
        )
        for c in rows
    ]
    return ConsultantListResponse(
        data=data,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=math.ceil(total / page_size) if page_size else 0,
    )


@router.get(
    "/api/consultants/{consultant_id}",
    response_model=ProfileResponse,
    summary="Get consultant by ID (admin or assigned recruiter)",
)
async def get_consultant_by_id(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")
    if current_user.role == "RECRUITER":
        await _assert_recruiter_mapped(db, current_user.id, consultant_id)

    consultant = await _get_consultant_or_404(db, consultant_id)
    count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == consultant_id)
    )
    exp_count = count_result.scalar_one()
    return await _consultant_to_profile_response(db, consultant, exp_count)


@router.put(
    "/api/consultants/{consultant_id}",
    response_model=ProfileResponse,
    summary="Update consultant profile (admin or assigned recruiter)",
)
async def update_consultant_by_id(
    consultant_id: int,
    payload: AdminConsultantUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN", "RECRUITER")
    if current_user.role == "RECRUITER":
        await _assert_recruiter_mapped(db, current_user.id, consultant_id)

    consultant = await _get_consultant_or_404(db, consultant_id)

    # BE-11: remember what matching reads, so a real change queues a rematch
    # (same fields as the consultant's own save; this screen has no title).
    def _match_fields():
        years = consultant.total_experience_years
        return (
            consultant.primary_skills,
            consultant.work_authorization,
            tuple(consultant.preferred_employment_types or ()),
            tuple(consultant.preferred_roles or ()),
            tuple(consultant.preferred_locations or ()),
            float(years) if years is not None else None,
            consultant.current_location,
        )

    match_before = _match_fields()

    # FIX: partial update — only the fields actually sent are written.
    sent = set(payload.model_fields_set)
    _apply_profile_fields(consultant, payload, sent)

    # Keep User.resume_info in sync so the consultant's own "My Profile"
    # (which reads title/summary/education/linkedin from there) and resume
    # generation show exactly what admin/recruiter just saved.
    if consultant.user_id:
        linked_user = (await db.execute(select(User).where(User.id == consultant.user_id))).scalars().first()
        if linked_user:
            info = dict(linked_user.resume_info or {})
            _merge_resume_info(info, payload, sent)
            linked_user.resume_info = info

    from resume_router import sync_base_resume_text
    await sync_base_resume_text(db, consultant, None, background_tasks)
    await _sync_experience_into_resume_info(db, consultant)

    await db.commit()
    await db.refresh(consultant)

    if _match_fields() != match_before:
        _trigger_consultant_rematch(consultant.id)

    count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == consultant_id)
    )
    exp_count = count_result.scalar_one()
    # PERF FIX: same as update_own_profile — skip the S3 round-trip on the
    # save response itself.
    return await _consultant_to_profile_response(db, consultant, exp_count, include_resume_size=False)


@router.post(
    "/api/admin/consultants",
    response_model=CreateConsultantResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new consultant profile + login (admin only)",
)
async def admin_create_consultant(
    payload: AdminConsultantCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Creates both the login (User, role=CONSULTANT) and the Consultant
    profile, optionally assigning the consultant to a recruiter. Returns a
    one-time temporary password matching AddConsultantDrawer.tsx's expected
    CreateConsultantResponseDTO shape ({ message, temp_password, ... }).
    """
    _require_role(current_user, "ADMIN")

    normalized_email = str(payload.email).lower().strip()
    existing_user = await db.execute(select(User).where(func.lower(User.email) == normalized_email))
    if existing_user.scalars().first():
        raise HTTPException(409, f"A user with email '{normalized_email}' already exists")
    existing_consultant = await db.execute(select(Consultant).where(func.lower(Consultant.email) == normalized_email))
    if existing_consultant.scalars().first():
        raise HTTPException(409, f"Consultant with email '{normalized_email}' already exists")

    recruiter_id_int: Optional[int] = None
    if payload.recruiter_id:
        try:
            recruiter_id_int = int(payload.recruiter_id)
        except (TypeError, ValueError):
            raise HTTPException(422, f"Invalid recruiter_id: {payload.recruiter_id}")
        r = await db.execute(
            select(User).where(User.id == recruiter_id_int, User.role == "RECRUITER", User.is_authorized == True)
        )
        if not r.scalars().first():
            raise HTTPException(404, f"Active recruiter with id={recruiter_id_int} not found")

    temp_password = _generate_temp_password()

    user = User(
        email=normalized_email,
        full_name=payload.name,
        role="CONSULTANT",
        is_authorized=True,
        # resume_info lives on User (not Consultant) — see generate_resume()
        # in resume_router.py, which reads target_user.resume_info to build
        # the AI resume draft. Previously this creation flow had no way to
        # set it at all, so every new consultant started with an empty
        # profile until someone separately edited them via Users → Edit.
        # FIX: seed resume_info from the create form so the JSON matches the
        # profile from day one; keys admin typed into the JSON still win.
        resume_info={
            **{k: v for k, v in {
                "full_name": payload.name,
                "email": normalized_email,
                "phone": payload.phone,
                "location": payload.current_location,
                "linkedin": payload.linkedin_url,
                "years_experience": payload.total_experience_years,
                "skills": [s.strip() for s in (payload.primary_skills or "").split(",") if s.strip()],
                "education": [e.model_dump() for e in payload.education],
            }.items() if v not in (None, "", [])},
            **(payload.resume_info or {}),
        },
    )
    # PERF: bcrypt hashing in a worker thread so it doesn't block the event loop.
    _set_password_on_user(user, await asyncio.to_thread(_hash_password, temp_password))
    db.add(user)
    await db.flush()  # populate user.id before creating the linked Consultant row

    consultant = Consultant(
        user_id=user.id,
        full_name=payload.name,
        email=normalized_email,
        phone=payload.phone,
        work_authorization=payload.work_auth,
        preferred_employment_types=payload.employment_prefs,
        primary_skills=payload.primary_skills or "",
        status="ACTIVE",
        preferred_roles=payload.preferred_roles,
        preferred_locations=payload.preferred_locations,
        current_location=payload.current_location,
        total_experience_years=payload.total_experience_years,
        linkedin_url=payload.linkedin_url,
        education=[e.model_dump() for e in payload.education],
        resume_rich_text=payload.resume_rich_text,
    )
    # availability_status isn't referenced elsewhere in this file, so only
    # set it if the model actually defines that column.
    if hasattr(Consultant, "availability_status"):
        consultant.availability_status = payload.availability_status

    db.add(consultant)
    await db.flush()  # populate consultant.id before the recruiter mapping

    if recruiter_id_int is not None:
        db.add(RecruiterConsultant(
            recruiter_id=recruiter_id_int,
            consultant_id=consultant.id,
            is_active=True,
        ))
        await db.flush()
        # BUG FIX: this inline assignment (recruiter picked on the create
        # form) wrote the RecruiterConsultant row directly instead of going
        # through RecruiterConsultantRepository.assign() / the
        # set_recruiters_for_consultant endpoint below — both of which
        # already notify the recruiter — so the recruiter never heard about
        # a consultant assigned to them at creation time. Runs in this same
        # transaction, before commit; never raises.
        from notification_helper import notify_consultant_assigned
        await notify_consultant_assigned(db, recruiter_id_int, consultant.id)

    await db.commit()
    await db.refresh(consultant)

    logger.info("Admin %s created consultant id=%s email=%s", current_user.email, consultant.id, consultant.email)

    return CreateConsultantResponse(
        message=f"Consultant '{consultant.full_name}' created successfully.",
        temp_password=temp_password,
        consultant_id=str(consultant.id),
        name=consultant.full_name or "",
        email=consultant.email or "",
    )


@router.patch(
    "/api/admin/consultants/{consultant_id}/deactivate",
    response_model=ProfileResponse,
    summary="Deactivate a consultant (admin only)",
)
async def deactivate_consultant(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    consultant = await _get_consultant_or_404(db, consultant_id)
    from auth import remember_status_before_inactive
    await remember_status_before_inactive(db, consultant)  # BE-13
    consultant.status = "INACTIVE"
    await db.commit()
    await db.refresh(consultant)
    logger.info("Admin %s deactivated consultant id=%s", current_user.email, consultant_id)
    return await _consultant_to_profile_response(db, consultant)


@router.patch(
    "/api/admin/consultants/{consultant_id}/activate",
    response_model=ProfileResponse,
    summary="Reactivate a consultant (admin only)",
)
async def activate_consultant(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    consultant = await _get_consultant_or_404(db, consultant_id)
    from auth import status_on_reactivation
    consultant.status = await status_on_reactivation(db, consultant)  # BE-13
    await db.commit()
    await db.refresh(consultant)
    return await _consultant_to_profile_response(db, consultant)