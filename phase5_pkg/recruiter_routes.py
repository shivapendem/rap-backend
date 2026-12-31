from __future__ import annotations

import json
import logging
import math
import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, cast, Text, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import (
    User,
    Consultant,
    RecruiterConsultant,
    Requirement,
    RequirementConsultantMatch,
    GeneratedResume,
    Application,
)
from auth import get_current_user
from permission_service import RECRUITER_CAN_TARGET_ANY_CONSULTANT

logger = logging.getLogger("phase5")
from .schemas import *
from .helpers import *

router = APIRouter()

@router.get(
    "/api/recruiter/requirements",
    response_model=RecruiterRequirementsListResponse,
    summary="Recruiter dashboard — all requirements, unfiltered",
    tags=["Phase5 - Recruiter Dashboard"],
)
async def get_all_requirements_for_recruiter(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    sortField: Optional[str] = Query(None),
    sortDir: Optional[str] = Query(None),
    roleSearch: Optional[str] = Query(None),
    experienceSearch: Optional[str] = Query(None),
    skillsSearch: Optional[str] = Query(None),
    workMode: Optional[str] = Query(None),
    dateFrom: Optional[str] = Query(None),
    dateTo: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    URL, query params, and response shape verified against
    lib/api/recruiter.api.ts fetchAllRequirementsAPI() and
    lib/types/recruiter.types.ts RequirementDTO / PaginatedResponse<T>
    (meta wrapper) / RequirementFilterParams.

    No apply-eligibility data here — this is the default unfiltered view;
    eligibility only applies once a consultant is selected, which is the
    separate GET /api/recruiter/consultants/{id}/requirements endpoint below.
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    roleSearch = _validate_filter_text(roleSearch, "roleSearch")
    experienceSearch = _validate_filter_text(experienceSearch, "experienceSearch")
    skillsSearch = _validate_filter_text(skillsSearch, "skillsSearch")
    work_mode_filter = _validate_work_mode(workMode)

    base_q = select(Requirement)
    count_q = select(func.count(Requirement.id))

    if current_user.role != "ADMIN":
        from account_mode import load_account_modes, public_or_own_clause
        _modes = await load_account_modes(db)
        _vis = public_or_own_clause(
            Requirement.mode,
            Requirement.account_email,
            _modes,
            [current_user.email or ""],
        )
        base_q = base_q.where(_vis)
        count_q = count_q.where(_vis)

    if roleSearch:
        base_q = base_q.where(Requirement.role.ilike(f"%{roleSearch}%"))
        count_q = count_q.where(Requirement.role.ilike(f"%{roleSearch}%"))
    # experience/skills live inside parsed_fields (JSON) rather than their
    # own columns, so match against the JSON blob cast to text — portable
    # across Postgres and the SQLite dev fallback, unlike JSONB path ops.
    if experienceSearch:
        base_q = base_q.where(cast(Requirement.parsed_fields, Text).ilike(f"%{experienceSearch}%"))
        count_q = count_q.where(cast(Requirement.parsed_fields, Text).ilike(f"%{experienceSearch}%"))
    if skillsSearch:
        base_q = base_q.where(cast(Requirement.parsed_fields, Text).ilike(f"%{skillsSearch}%"))
        count_q = count_q.where(cast(Requirement.parsed_fields, Text).ilike(f"%{skillsSearch}%"))
    if work_mode_filter:
        base_q = base_q.where(Requirement.work_mode == work_mode_filter)
        count_q = count_q.where(Requirement.work_mode == work_mode_filter)
    # dateFrom/dateTo/status were accepted as query params but never applied
    # to the query below — the FilterBar's date range and status filters had
    # no effect at all. Applying them now.
    if dateFrom:
        try:
            df = datetime.fromisoformat(dateFrom).replace(hour=0, minute=0, second=0, microsecond=0)
            base_q = base_q.where(Requirement.received_date >= df)
            count_q = count_q.where(Requirement.received_date >= df)
        except ValueError:
            raise HTTPException(status_code=422, detail="dateFrom must be an ISO date (YYYY-MM-DD)")
    if dateTo:
        try:
            dt = datetime.fromisoformat(dateTo).replace(hour=23, minute=59, second=59, microsecond=999999)
            base_q = base_q.where(Requirement.received_date <= dt)
            count_q = count_q.where(Requirement.received_date <= dt)
        except ValueError:
            raise HTTPException(status_code=422, detail="dateTo must be an ISO date (YYYY-MM-DD)")
    if status:
        # This endpoint never joins RequirementConsultantMatch, so the
        # displayed status (_match_status_to_recruiter_requirement_status
        # called with match_status=None below) can only ever resolve to
        # "New" or "Matched" — mirror that same two-way split here rather
        # than filtering on the raw NEW/REVIEWING/SUBMITTED/... DB values,
        # which the frontend never sends.
        if status == "New":
            base_q = base_q.where(Requirement.status == "NEW")
            count_q = count_q.where(Requirement.status == "NEW")
        elif status == "Matched":
            base_q = base_q.where(Requirement.status != "NEW")
            count_q = count_q.where(Requirement.status != "NEW")
        else:
            # "Resume Ready" / "Applied" / "Needs Review" / "Rejected" can't
            # occur on this unfiltered list (those only exist once a
            # consultant match exists) — correctly yields zero rows rather
            # than silently ignoring the filter and showing everything.
            base_q = base_q.where(False)
            count_q = count_q.where(False)

    allowed_sort = {"received_date", "role", "vendor", "client", "status", "created_at"}
    sort_col_name = sortField if sortField in allowed_sort else "received_date"
    sort_col = getattr(Requirement, sort_col_name)
    base_q = base_q.order_by(sort_col.desc() if sortDir != "asc" else sort_col.asc())

    total = (await db.execute(count_q)).scalar_one()
    results = (
        await db.execute(base_q.offset((page - 1) * pageSize).limit(pageSize))
    ).scalars().all()

    # Batch-load matched consultant names for every requirement on this
    # page in one query, scoped to the recruiter's own active roster (ADMIN
    # sees matches from any consultant). Avoids an N+1 query per row.
    req_ids = [r.id for r in results]
    matches_by_req: dict[int, list[str]] = {}
    if req_ids:
        matches_q = (
            select(RequirementConsultantMatch.requirement_id, Consultant.full_name)
            .join(Consultant, Consultant.id == RequirementConsultantMatch.consultant_id)
            .join(User, User.id == Consultant.user_id)
            .where(
                RequirementConsultantMatch.requirement_id.in_(req_ids),
                Consultant.status == "ACTIVE",
                User.is_authorized == True,
                # BUG FIX — same gap as the other requirement-list queries
                # in this file: no status filter meant this "matched
                # consultants" list included NOT_ELIGIBLE rows too,
                # disagreeing with Pending Applications and the admin
                # Requirements screen for the same requirement.
                RequirementConsultantMatch.status == "MATCHING",
            )
        )
        if current_user.role == "RECRUITER":
            assigned_result = await db.execute(
                select(RecruiterConsultant.consultant_id).where(
                    RecruiterConsultant.recruiter_id == current_user.id,
                    RecruiterConsultant.is_active == True,
                )
            )
            assigned_ids = [row[0] for row in assigned_result.all()]
            matches_q = matches_q.where(RequirementConsultantMatch.consultant_id.in_(assigned_ids))

        for req_id, name in (await db.execute(matches_q)).all():
            matches_by_req.setdefault(req_id, []).append(name)

    data = [
        RecruiterRequirementResponse(
            id=str(r.id),
            role=r.role,
            vendor=r.vendor or "",
            client=r.client or "",
            location=r.location or "",
            employmentTypes=_employment_types_for_recruiter(r.employment_types),
            workMode=_work_mode_for_recruiter(r.work_mode),
            receivedDate=r.received_date.isoformat() if r.received_date else "",
            status=_match_status_to_recruiter_requirement_status(None, r.status),
            jobDescription=r.job_description or "",
            parsedFields=RecruiterParsedFieldsDTO(
                experience=str((r.parsed_fields or {}).get("experience", "")) if r.parsed_fields else "",
                skills=_coerce_skills_list((r.parsed_fields or {}).get("skills")) if r.parsed_fields else [],
                education=str((r.parsed_fields or {}).get("education", "")) if r.parsed_fields else "",
                budget=r.rate or "",
            ),
            vendorContact=VendorContactDTO(**_parse_vendor_contact(r.vendor_contact)),
            matchedConsultants=matches_by_req.get(r.id, []),
        )
        for r in results
    ]

    return RecruiterRequirementsListResponse(
        data=data,
        meta=PaginationMetaDTO(
            page=page, pageSize=pageSize, total=total,
            totalPages=math.ceil(total / pageSize) if total else 1,
        ),
    )


@router.get(
    "/api/recruiter/consultants/{consultant_id}/requirements",
    response_model=ConsultantFilteredRequirementsListResponse,
    summary="Recruiter dashboard — requirements assigned to one consultant, with apply eligibility",
    tags=["Phase5 - Recruiter Dashboard"],
)
async def get_consultant_requirements_for_recruiter(
    consultant_id: int,
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    roleSearch: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    experienceSearch: Optional[str] = Query(None),
    skillsSearch: Optional[str] = Query(None),
    workMode: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    URL and response shape verified against lib/api/recruiter.api.ts
    fetchConsultantRequirementsAPI() and recruiter.types.ts
    ConsultantRequirementDTO / PaginatedResponse<T> (meta wrapper).

    PERFORMANCE: applications for this consultant are batch-loaded once
    for the page (1 query) instead of once per row inside the eligibility check.
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    consultant = await _validate_consultant_id_exists(db, consultant_id)

    if current_user.role == "RECRUITER":
        rc = (await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )).scalars().first()
        if not rc:
            raise HTTPException(status_code=403, detail="Consultant not assigned to this recruiter")

    roleSearch = _validate_filter_text(roleSearch, "roleSearch")
    experienceSearch = _validate_filter_text(experienceSearch, "experienceSearch")
    skillsSearch = _validate_filter_text(skillsSearch, "skillsSearch")
    work_mode_filter = _validate_work_mode(workMode)

    base_q = (
        select(Requirement, RequirementConsultantMatch, GeneratedResume)
        .join(RequirementConsultantMatch, RequirementConsultantMatch.requirement_id == Requirement.id)
        .outerjoin(
            GeneratedResume,
            (GeneratedResume.requirement_id == Requirement.id)
            & (GeneratedResume.consultant_id == consultant_id)
            & (GeneratedResume.is_final == True),
        )
    )
    filters = [
        RequirementConsultantMatch.consultant_id == consultant_id,
        # BUG FIX — same as the consultant's own /api/consultant/requirements
        # endpoint: no status filter meant NOT_ELIGIBLE rows showed as
        # "Matched" here too, disagreeing with both the consultant's own
        # screen and Pending Applications for the same consultant.
        RequirementConsultantMatch.status.in_(["MATCHING", "APPLIED", "REJECTED"]),
    ]
    # Recruiters see public requirements and private ones from their own
    # mailbox, the same rule as GET /api/recruiter/requirements above.
    if current_user.role != "ADMIN":
        from account_mode import load_account_modes, public_or_own_clause
        filters.append(public_or_own_clause(
            Requirement.mode, Requirement.account_email,
            await load_account_modes(db), [current_user.email or ""],
        ))
    if roleSearch:
        filters.append(Requirement.role.ilike(f"%{roleSearch}%"))
    if search:
        search_term = f"%{search}%"
        filters.append(or_(
            Requirement.role.ilike(search_term),
            Requirement.vendor_email.ilike(search_term)
        ))
    if experienceSearch:
        filters.append(cast(Requirement.parsed_fields, Text).ilike(f"%{experienceSearch}%"))
    if skillsSearch:
        filters.append(cast(Requirement.parsed_fields, Text).ilike(f"%{skillsSearch}%"))
    if work_mode_filter:
        filters.append(Requirement.work_mode == work_mode_filter)
    # BUG FIX: this endpoint accepted a `status` query param but never
    # actually used it anywhere — a recruiter filtering this consultant's
    # requirements by status got every status back regardless, silently.
    # Same SQL-level approach as the consultant's own endpoint, reversing
    # _match_status_to_recruiter_requirement_status()'s mapping (New |
    # Matched | Resume Ready | Applied | Rejected).
    if status == "Matched":
        filters.append(RequirementConsultantMatch.status == "MATCHING")
        filters.append(or_(
            RequirementConsultantMatch.resume_status.is_(None),
            RequirementConsultantMatch.resume_status.notin_(["RESUME_GENERATED", "READY_TO_APPLY"]),
        ))
    elif status == "Resume Ready":
        filters.append(RequirementConsultantMatch.status == "MATCHING")
        filters.append(RequirementConsultantMatch.resume_status.in_(["RESUME_GENERATED", "READY_TO_APPLY"]))
    elif status == "Applied":
        filters.append(RequirementConsultantMatch.status == "APPLIED")
    elif status == "Rejected":
        filters.append(RequirementConsultantMatch.status == "REJECTED")

    base_q = base_q.where(and_(*filters))

    count_q = select(func.count()).select_from(
        select(RequirementConsultantMatch.id)
        .join(Requirement, Requirement.id == RequirementConsultantMatch.requirement_id)
        .where(and_(*filters))
        .subquery()
    )
    total = (await db.execute(count_q)).scalar_one()

    results = (
        await db.execute(
            base_q.order_by(Requirement.received_date.desc().nullslast())
            .offset((page - 1) * pageSize).limit(pageSize)
        )
    ).all()

    # Batch-load sent applications for this page — eliminates the per-row
    # Application query inside _check_apply_eligibility.
    page_requirement_ids = [req.id for req, _, _ in results]
    sent_application_req_ids: set[int] = set()
    if page_requirement_ids:
        sent_rows = (await db.execute(
            select(Application.requirement_id).where(
                Application.consultant_id == consultant_id,
                Application.requirement_id.in_(page_requirement_ids),
                Application.status == "SENT",
            )
        )).scalars().all()
        sent_application_req_ids = set(sent_rows)

    # Same consultant on every row: compute profile completeness once.
    _profile_once = None
    if results:
        try:
            from phase3 import consultant_profile_completeness
            _profile_once = await consultant_profile_completeness(db, consultant)
        except Exception:
            _profile_once = None

    data: List[ConsultantFilteredRequirementResponse] = []
    for req, match, resume in results:
        can_apply, _reason = await _check_apply_eligibility(
            db, current_user, req,
            selected_consultant_id=consultant_id,
            preloaded_consultant=consultant,
            preloaded_match=match,
            preloaded_has_sent_application=req.id in sent_application_req_ids,
            preloaded_profile=_profile_once,
        )
        resume_status = "ready" if (resume and resume.generation_status == "COMPLETED") else "not_generated"

        data.append(ConsultantFilteredRequirementResponse(
            id=str(req.id),
            role=req.role,
            vendor=req.vendor or "",
            client=req.client or "",
            location=req.location or "",
            employmentTypes=_employment_types_for_recruiter(req.employment_types),
            workMode=_work_mode_for_recruiter(req.work_mode),
            receivedDate=req.received_date.isoformat() if req.received_date else "",
            status=_match_status_to_recruiter_requirement_status(match.status, req.status, match.resume_status),
            jobDescription=req.job_description or "",
            parsedFields=RecruiterParsedFieldsDTO(
                experience=str((req.parsed_fields or {}).get("experience", "")) if req.parsed_fields else "",
                skills=_coerce_skills_list((req.parsed_fields or {}).get("skills")) if req.parsed_fields else [],
                education=str((req.parsed_fields or {}).get("education", "")) if req.parsed_fields else "",
                budget=req.rate or "",
            ),
            vendorContact=VendorContactDTO(**_parse_vendor_contact(req.vendor_contact)),
            matchScore=float(match.match_score),
            matchedSkills=match.matched_skills or [],
            missingSkills=match.missing_skills or [],
            matchReason=match.match_reason or "",
            resumeStatus=resume_status,
            alreadyApplied=req.id in sent_application_req_ids,
            gmailConnected=consultant.gmail_connected,
            atsScore=float(resume.ats_score) if resume and resume.ats_score is not None else 0.0,
        ))

    return ConsultantFilteredRequirementsListResponse(
        data=data,
        meta=PaginationMetaDTO(
            page=page, pageSize=pageSize, total=total,
            totalPages=math.ceil(total / pageSize) if total else 1,
        ),
    )


@router.get(
    "/api/requirements/{requirement_id}/detail",
    response_model=RequirementDetailResponse,
    summary="Full requirement detail (for modal/page)",
    tags=["Phase5 - Shared"],
)
async def get_requirement_detail(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns full requirement including job_description for the detail modal."""
    req = await _validate_requirement_id_exists(db, requirement_id)

    from account_mode import load_account_modes, effective_mode
    _modes = await load_account_modes(db)
    is_private = effective_mode(req.mode, req.account_email, _modes) == "private"
    req_account_email = (req.account_email or "").lower().strip()

    if current_user.role == "RECRUITER" and is_private:
        if req_account_email != (current_user.email or "").lower().strip():
            raise HTTPException(status_code=403, detail="Private requirement is not accessible")

    # Consultants can only view requirements assigned to them —
    # RequirementConsultantMatch is the single source of truth for that.
    if current_user.role == "CONSULTANT":
        consultant = await _get_consultant_for_user(db, current_user)
        match = (await db.execute(
            select(RequirementConsultantMatch).where(
                RequirementConsultantMatch.requirement_id == requirement_id,
                RequirementConsultantMatch.consultant_id == consultant.id,
            )
        )).scalars().first()
        if not match:
            raise HTTPException(status_code=403, detail="Requirement not assigned to you")
        if is_private:
            rec_emails = {
                (e or "").lower().strip()
                for e in (await db.execute(
                    select(User.email)
                    .join(RecruiterConsultant, RecruiterConsultant.recruiter_id == User.id)
                    .where(
                        RecruiterConsultant.consultant_id == consultant.id,
                        RecruiterConsultant.is_active == True,
                    )
                )).scalars().all()
                if (e or "").strip()
            }
            if req_account_email not in rec_emails:
                raise HTTPException(status_code=403, detail="Private requirement is not accessible")

    from permission_service import open_requirement_ids
    return RequirementDetailResponse(
        apply_open=bool(await open_requirement_ids(db, current_user, [req])),
        id=str(req.id),
        role=req.role,
        vendor=req.vendor,
        vendor_email=req.vendor_email,
        client=req.client,
        location=req.location,
        work_mode=req.work_mode,
        employment_types=req.employment_types,
        rate=req.rate,
        duration=req.duration,
        job_description=req.job_description,
        status=req.status,
        received_date=req.received_date.isoformat() if req.received_date else None,
        parse_confidence=float(req.parse_confidence) if req.parse_confidence else None,
        # BUG FIX: parsed_fields['skills'] (see parser.py) was parsed off
        # every incoming JD but never made it into this response, so the
        # frontend had no requirement-side skills to compare a candidate's
        # primary skills against for the application-template {skills} fill.
        skills=(req.parsed_fields or {}).get("skills") if req.parsed_fields else None,
        raw_email_id=str(req.raw_email_id) if getattr(req, "raw_email_id", None) else None,
    )


@router.get(
    "/api/recruiter/applications",
    response_model=PaginatedRecruiterApplications,
    summary="Recruiter view of all applications",
    tags=["Phase5 - Recruiter Dashboard"],
)
async def get_recruiter_applications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    consultant_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    # Day-wise filter (Today / 7 days / 30 days / Custom) — ISO timestamps.
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns a typed, paginated response (Pydantic model, not a raw dict).
    total respects the consultant_id filter when present.

    BUG FIX: sent_at ordering was previously hardcoded desc with no way
    for a caller to request asc — the frontend was compensating by
    re-sorting only the current page's already-fixed rows client-side,
    which is incoherent across page boundaries (page 2 wouldn't continue
    the same sequence, since the underlying data was always fetched
    server-side in descending order regardless of what the UI showed).
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    q = select(Application, Requirement, Consultant, User) \
        .join(Requirement, Requirement.id == Application.requirement_id) \
        .join(Consultant, Consultant.id == Application.consultant_id) \
        .outerjoin(User, User.id == Application.recruiter_id)
    # NOTE: joined to Requirement/Consultant the same way as q above —
    # required so the `search` filter below (which references
    # Consultant.full_name / Requirement.role / vendor / client) can be
    # applied to count_q too, not just q. Application-only filters
    # (consultant_id, status) would have worked fine against a bare
    # func.count(Application.id), but count_q needs the same FROM-clause
    # as q for any filter that touches a joined table.
    count_q = (
        select(func.count(Application.id))
        .select_from(Application)
        .join(Requirement, Requirement.id == Application.requirement_id)
        .join(Consultant, Consultant.id == Application.consultant_id)
    )
    # Per-status counts for the "All Statuses" dropdown (same joins).
    counts_q = (
        select(Application.status, func.count(Application.id))
        .select_from(Application)
        .join(Requirement, Requirement.id == Application.requirement_id)
        .join(Consultant, Consultant.id == Application.consultant_id)
    )

    # BUG FIX: this only ever restricted by RecruiterConsultant assignment
    # when a specific consultant_id filter was passed. The frontend's
    # ApplicationsTable never sends consultant_id for the recruiter view
    # (only the admin view supports that filter today), so every recruiter
    # hitting this endpoint saw every application from every consultant in
    # the system — not just the ones assigned to them, despite the page
    # itself being labeled "applications sent on behalf of your
    # consultants". Scope to the recruiter's active assignments whenever
    # no explicit consultant_id is given, same as every other recruiter-
    # facing endpoint (e.g. _assert_recruiter_mapped) already does.
    # Recruiter tracker shows applications sent for ANY consultant (same
    # rule as Apply: RECRUITER_CAN_TARGET_ANY_CONSULTANT). Flag off → old
    # assigned-only scope.
    if current_user.role == "RECRUITER" and not consultant_id and not RECRUITER_CAN_TARGET_ANY_CONSULTANT:
        assigned_result = await db.execute(
            select(RecruiterConsultant.consultant_id).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.is_active == True,
            )
        )
        assigned_ids = [row[0] for row in assigned_result.all()]
        q = q.where(Application.consultant_id.in_(assigned_ids))
        count_q = count_q.where(Application.consultant_id.in_(assigned_ids))
        counts_q = counts_q.where(Application.consultant_id.in_(assigned_ids))

    filters = []

    if consultant_id:
        try:
            ids = [int(x.strip()) for x in consultant_id.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid consultant_id format")

        if ids:
            if current_user.role == "RECRUITER" and not RECRUITER_CAN_TARGET_ANY_CONSULTANT:
                rcs = (await db.execute(
                    select(RecruiterConsultant.consultant_id).where(
                        RecruiterConsultant.recruiter_id == current_user.id,
                        RecruiterConsultant.consultant_id.in_(ids),
                        RecruiterConsultant.is_active == True,
                    )
                )).scalars().all()
                if len(set(rcs)) != len(set(ids)):
                    raise HTTPException(status_code=403, detail="One or more consultants not assigned to you")
            filters.append(Application.consultant_id.in_(ids))

    # One or more statuses (multi-select dropdown), see _status_in. Kept
    # aside so the status counts below can ignore it.
    status_clause = _status_in(Application.status, status) if status and status.strip() else None

    # Day-wise filter: sent time, or created time for rows never sent
    # (pending / failed have no sent_at).
    def _parse_dt(v: Optional[str]):
        if not v:
            return None
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format")
    _from, _to = _parse_dt(date_from), _parse_dt(date_to)
    _when = func.coalesce(Application.sent_at, Application.created_at)
    if _from:
        filters.append(_when >= _from)
    if _to:
        filters.append(_when <= _to)

    # Recruiters see only the applications they sent themselves
    # (recruiter_id = sender). Admins still see everything.
    if current_user.role == "RECRUITER":
        filters.append(Application.recruiter_id == current_user.id)

    # Search across the fields actually visible in the table — consultant
    # name, role, vendor, and client — so a recruiter can find an
    # application without knowing which specific field it's in.
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(
            or_(
                Consultant.full_name.ilike(term),
                Requirement.role.ilike(term),
                Requirement.vendor.ilike(term),
                Requirement.client.ilike(term),
            )
        )

    # Status counts: every filter except status.
    if filters:
        counts_q = counts_q.where(and_(*filters))
    _by_status = {
        (st or "").upper(): n
        for st, n in (await db.execute(counts_q.group_by(Application.status))).all()
    }
    status_counts = {
        "ALL": sum(_by_status.values()),
        "SENT": _by_status.get("SENT", 0),
        "PENDING": _by_status.get("PENDING", 0),
        "FAILED": _by_status.get("FAILED", 0) + _by_status.get("QUEUED", 0),
    }

    if status_clause is not None:
        filters.append(status_clause)
        _vals = {v.strip().upper() for v in status.split(",") if v.strip()}
        if "FAILED" in _vals:
            _vals.add("QUEUED")
        total = sum(_by_status.get(s, 0) for s in _vals)
    else:
        total = status_counts["ALL"]

    if filters:
        q = q.where(and_(*filters))

    order_col = _when.asc().nullslast() if sort_dir == "asc" else _when.desc().nullslast()
    results = (await db.execute(
        q.order_by(order_col, Application.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()

    from permission_service import open_application_pairs
    open_pairs = await open_application_pairs(db, [(app.requirement_id, app.consultant_id) for app, *_ in results if app.status == "FAILED"])
    data = [
        RecruiterApplicationRow(
            application_id=str(app.id),
            consultant_name=cons.full_name,
            consultant_id=str(cons.id),
            requirement_id=str(req.id),
            role=req.role,
            vendor=req.vendor,
            vendor_email=app.vendor_email,
            status=app.status,
            sent_at=app.sent_at.isoformat() if app.sent_at else None,
            client=req.client,
            gmail_message_id=app.gmail_message_id,
            resume_id=str(app.generated_resume_id) if app.generated_resume_id else None,
            resume_available=bool(app.generated_resume_id or app.resume_attachment_path),
            sent_by_name=sender.full_name if sender else cons.full_name,
            sent_by_role=sender.role if sender else "CONSULTANT",
            consultant_email=cons.email,
            error_message=app.error_message if app.status == "FAILED" else None,
            retry_open=app.status != "FAILED" or (app.requirement_id, app.consultant_id) in open_pairs,
        )
        for app, req, cons, sender in results
    ]

    return PaginatedRecruiterApplications(
        data=data,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=math.ceil(total / page_size) if total else 1,
        status_counts=status_counts,
    )


async def _replay_scope(db: AsyncSession, current_user: User) -> Optional[int]:
    """Role check; for a consultant, the only consultant id they may replay for."""
    _require_role(current_user, "RECRUITER", "ADMIN", "CONSULTANT")
    if current_user.role == "CONSULTANT":
        return (await _get_consultant_for_user(db, current_user)).id
    return None


async def _replay_one(
    db: AsyncSession, application_id: int, current_user: User, own_consultant_id: Optional[int],
    bulk: bool = False,
) -> None:
    """Put one FAILED application's email back in the send queue. Does not commit."""
    from models import EmailQueue

    app = (await db.execute(select(Application).where(Application.id == application_id))).scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")
    if current_user.role == "RECRUITER" and app.recruiter_id != current_user.id:
        raise HTTPException(status_code=404, detail="Application not found")
    if current_user.role == "CONSULTANT":
        if app.consultant_id != own_consultant_id:
            raise HTTPException(status_code=404, detail="Application not found")
    if app.status != "FAILED":
        raise HTTPException(status_code=400, detail="Only failed applications can be retried")

    item = (await db.execute(
        select(EmailQueue)
        .where(
            EmailQueue.consultant_id == app.consultant_id,
            EmailQueue.requirement_id == app.requirement_id,
            EmailQueue.status == "FAILED",
        )
        .order_by(EmailQueue.id.desc())
    )).scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="There is no queued email to retry. Please apply for this job again.")

    # Same re-queue as the Email Queue's Retry (queue item QUEUED, application
    # QUEUED, match back to APPLIED), so both screens behave identically.
    from email_queue import may_already_be_sent, requeue_failed_queue_item
    if bulk and may_already_be_sent(item):
        raise HTTPException(
            status_code=409,
            detail="This may already have been sent. Check the Gmail Sent folder, then retry it on its own.",
        )
    await requeue_failed_queue_item(db, item, app)


@router.post(
    "/api/recruiter/applications/{application_id}/retry",
    summary="Replay a failed application email",
    tags=["Phase5 - Recruiter Dashboard"],
)
@router.post(
    "/api/consultant/applications/{application_id}/retry",
    summary="Replay a failed application email (consultant)",
    tags=["Phase5 - Consultant Dashboard"],
)
async def retry_failed_application(
    application_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Puts a FAILED application's email back in the send queue (Retry send
    in the tracker popup). The existing queue worker sends it again, so
    the normal send gap, attachments and status updates all apply.
    Recruiters can retry only applications they sent; admins any;
    consultants only their own applications.
    The application is marked QUEUED (not PENDING) so the tracker can show
    "Replaying" instead of the "Apply" button until the worker sends it.
    """
    own_consultant_id = await _replay_scope(db, current_user)
    await _replay_one(db, application_id, current_user, own_consultant_id)
    await db.commit()
    return {"success": True, "message": "Queued again. It will be sent shortly."}


class BulkReplayRequest(BaseModel):
    ids: List[int] = Field(min_length=1, max_length=500)


@router.post(
    "/api/recruiter/applications/retry-bulk",
    summary="Replay many failed application emails",
    tags=["Phase5 - Recruiter Dashboard"],
)
@router.post(
    "/api/consultant/applications/retry-bulk",
    summary="Replay many failed application emails (consultant)",
    tags=["Phase5 - Consultant Dashboard"],
)
async def retry_failed_applications_bulk(
    body: BulkReplayRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Same as the single replay above, for many applications in one request.
    An application that can't be replayed is reported in `failed` and does
    not stop the others.
    """
    own_consultant_id = await _replay_scope(db, current_user)
    ok_ids: List[int] = []
    failed: List[dict] = []
    ids = list(dict.fromkeys(body.ids))
    for application_id in ids:
        try:
            await _replay_one(db, application_id, current_user, own_consultant_id, bulk=len(ids) > 1)
            # The next row must see this queue item as already re-queued.
            await db.flush()
            ok_ids.append(application_id)
        except HTTPException as exc:
            failed.append({"id": application_id, "detail": exc.detail})
    await db.commit()
    return {"ok_ids": ok_ids, "failed": failed}


@router.get(
    "/api/recruiter/applications/consultants",
    summary="Candidates that have applications (tracker dropdown)",
    tags=["Phase5 - Recruiter Dashboard"],
)
async def get_recruiter_application_consultants(
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Applications Tracker candidate dropdown: every consultant with at least
    one application (optionally of the given status, e.g. SENT) — not only
    the recruiter's assigned roster. Shape matches /api/resume/consultants
    rows the dropdown already reads (consultant_id, name, email).
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    q = (
        select(Consultant.id, Consultant.full_name, Consultant.email)
        .join(Application, Application.consultant_id == Consultant.id)
        .distinct()
    )
    if status:
        q = q.where(_status_in(Application.status, status))

    # Recruiter dropdown lists only candidates from applications they sent.
    if current_user.role == "RECRUITER":
        q = q.where(Application.recruiter_id == current_user.id)

    if current_user.role == "RECRUITER" and not RECRUITER_CAN_TARGET_ANY_CONSULTANT:
        q = q.where(
            Consultant.id.in_(
                select(RecruiterConsultant.consultant_id).where(
                    RecruiterConsultant.recruiter_id == current_user.id,
                    RecruiterConsultant.is_active == True,
                )
            )
        )

    rows = (await db.execute(q)).all()
    result = [
        {"consultant_id": cid, "name": name or email, "email": email}
        for cid, name, email in rows
    ]
    result.sort(key=lambda r: (r["name"] or "").lower())
    return result


@router.post(
    "/api/admin/resumes/generate",
    response_model=GenerateResumeResponse,
    summary="Trigger resume generation for a consultant+requirement",
    tags=["Phase5 - Shared"],
)
async def generate_resume(
    body: GenerateResumeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Triggers Phase 6's actual AI resume generation pipeline synchronously
    (no Celery worker exists in this codebase yet — see phase6.py
    _run_generation_pipeline for the real AI tailor -> ATS score -> DOCX/PDF flow).
    Broadcasts 'resume_generated' WebSocket event with the real outcome once done.
    """
    _require_role(current_user, "ADMIN", "RECRUITER")

    consultant = await _validate_consultant_id_exists(db, body.consultant_id)
    requirement = await _validate_requirement_id_exists(db, body.requirement_id)

    # Verify match exists
    match = (await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.requirement_id == body.requirement_id,
            RequirementConsultantMatch.consultant_id == body.consultant_id,
        )
    )).scalars().first()
    if not match:
        raise HTTPException(status_code=404, detail="No match found for this consultant+requirement")

    if not requirement.job_description:
        raise HTTPException(status_code=422, detail="Requirement has no job description.")

    # Broadcast "started" immediately so connected dashboards show a spinner
    await _broadcast_event("resume_generation_started", {
        "consultant_id": str(body.consultant_id),
        "requirement_id": str(body.requirement_id),
    })

    # Call Phase 6's real pipeline — AI tailor -> validate -> ATS score -> DOCX/PDF -> store
    from phase6 import _run_generation_pipeline

    try:
        resume = await _run_generation_pipeline(
            db=db,
            consultant=consultant,
            requirement=requirement,
            match=match,
            current_user=current_user,
            attempt=1,
        )
    except HTTPException as exc:
        await _broadcast_event("resume_generation_failed", {
            "consultant_id": str(body.consultant_id),
            "requirement_id": str(body.requirement_id),
            "error": exc.detail,
        })
        raise

    # Broadcast the real completed result — pdf_url/generation_status are already
    # set correctly by phase6.py's _run_generation_pipeline itself
    await _broadcast_event("resume_generated", {
        "resume_id": str(resume.id),
        "consultant_id": str(body.consultant_id),
        "requirement_id": str(body.requirement_id),
        "status": resume.generation_status,
        "ats_score": float(resume.ats_score) if resume.ats_score is not None else None,
    })

    return GenerateResumeResponse(
        success=resume.status == "READY",
        message=(
            f"Resume generated. ATS score: {resume.ats_score}."
            if resume.status == "READY"
            else f"Resume generated but ATS score ({resume.ats_score}) is below 80. Manual review required."
        ),
        resume_id=str(resume.id),
        generation_status=resume.generation_status,
    )


@router.get(
    "/api/dashboard/stats",
    response_model=DashboardStatsResponse,
    summary="Role-specific dashboard statistics",
    tags=["Phase5 - Shared"],
)
async def dashboard_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    PERFORMANCE: each branch issues a single query with multiple scalar
    subqueries (one round trip) instead of 3 separate sequential count queries.
    """
    if current_user.role == "CONSULTANT":
        consultant = await _get_consultant_for_user(db, current_user)

        assigned_sq = (
            select(func.count(RequirementConsultantMatch.id))
            .where(
                RequirementConsultantMatch.consultant_id == consultant.id,
                # BUG FIX — same gap as the requirements-list queries in
                # this file: no status filter meant this dashboard count
                # included NOT_ELIGIBLE rows too, disagreeing with the
                # consultant's own Requirements list right below it on
                # the same dashboard.
                RequirementConsultantMatch.status.in_(["MATCHING", "APPLIED", "REJECTED"]),
            )
            .scalar_subquery()
        )
        applied_sq = (
            select(func.count(Application.id))
            .where(Application.consultant_id == consultant.id, Application.status == "SENT")
            .scalar_subquery()
        )
        resumes_sq = (
            select(func.count(GeneratedResume.id))
            .where(GeneratedResume.consultant_id == consultant.id, GeneratedResume.is_final == True)
            .scalar_subquery()
        )

        row = (await db.execute(select(assigned_sq, applied_sq, resumes_sq))).one()
        total_assigned, total_applied, total_resumes = row

        return DashboardStatsResponse(
            role="CONSULTANT",
            total_assigned=total_assigned,
            total_applied=total_applied,
            total_resumes_generated=total_resumes,
        )
    else:
        reqs_sq = select(func.count(Requirement.id)).scalar_subquery()
        cons_sq = (
            select(func.count(Consultant.id))
            .where(Consultant.status == "ACTIVE")
            .scalar_subquery()
        )
        apps_sq = (
            select(func.count(Application.id))
            .where(Application.status == "SENT")
            .scalar_subquery()
        )

        row = (await db.execute(select(reqs_sq, cons_sq, apps_sq))).one()
        total_reqs, total_cons, total_apps = row

        return DashboardStatsResponse(
            role=current_user.role,
            total_requirements=total_reqs,
            total_consultants=total_cons,
            total_applications_sent=total_apps,
        )


@router.websocket("/api/ws/dashboard")
async def dashboard_websocket(
    websocket: WebSocket,
    token: Optional[str] = Query(None),
):
    """
    WebSocket endpoint for real-time dashboard updates.
    Client connects: ws://host/api/ws/dashboard?token=JWT
    Events: new_requirement, requirement_assigned, application_updated, resume_generated
    """
    await websocket.accept()

    # JWT auth via query param
    if not token:
        await websocket.send_text(json.dumps({"error": "token required"}))
        await websocket.close(code=4001)
        return

    try:
        from auth import decode_access_token
        payload = decode_access_token(token)
    except Exception:
        await websocket.send_text(json.dumps({"error": "invalid token"}))
        await websocket.close(code=4001)
        return

    email = (payload.get("sub") or "").strip().lower()
    if not email:
        await websocket.send_text(json.dumps({"error": "invalid token"}))
        await websocket.close(code=4001)
        return

    # Verify DB authorization and active consultant status
    from database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        user = (await db.execute(
            select(User).where(func.lower(User.email) == email)
        )).scalars().first()
        from auth import is_token_revoked
        if not user or not user.is_authorized or await is_token_revoked(db, token):
            await websocket.send_text(json.dumps({"error": "unauthorized"}))
            await websocket.close(code=4003)
            return

        own_cid = None
        assigned_cids: set[int] = set()
        if user.role == "CONSULTANT":
            cons = (await db.execute(
                select(Consultant).where(Consultant.user_id == user.id)
            )).scalars().first()
            if not cons or cons.status == "INACTIVE":
                await websocket.send_text(json.dumps({"error": "account inactive"}))
                await websocket.close(code=4003)
                return
            own_cid = cons.id
        elif user.role == "RECRUITER":
            rc_ids = (await db.execute(
                select(RecruiterConsultant.consultant_id).where(
                    RecruiterConsultant.recruiter_id == user.id,
                    RecruiterConsultant.is_active == True,
                )
            )).scalars().all()
            assigned_cids = set(rc_ids)

    _ws_connections[websocket] = {
        "user_id": user.id,
        "role": user.role,
        "consultant_id": own_cid,
        "assigned_consultant_ids": assigned_cids,
    }
    logger.info(f"WS connected: {user.email} (role={user.role}) — total={len(_ws_connections)}")

    # Send welcome
    await websocket.send_text(json.dumps({
        "event": "connected",
        "payload": {"user": user.email, "role": user.role},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }))

    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        logger.info(f"WS disconnected: {user.email}")
    finally:
        _ws_connections.pop(websocket, None)