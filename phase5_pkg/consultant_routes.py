from __future__ import annotations

import json
import logging
import math
import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel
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
    "/api/consultant/requirements",
    response_model=ConsultantRequirementsListResponse,
    summary="Consultant dashboard — assigned requirements with resume + apply eligibility",
    tags=["Phase5 - Consultant Dashboard"],
)
async def get_consultant_requirements(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    roleKeyword: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    workMode: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    employmentTypes: Optional[List[str]] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    URL and response shape verified against services/consultantService.ts
    fetchRequirementsReal() and types/consultant.ts RequirementDTO /
    PaginatedResponse<T> (flat, no meta wrapper) / RequirementsQueryParams
    (roleKeyword, workMode, status — not role/location/employment_type).

    PERFORMANCE: applications for this consultant are batch-loaded once
    before the row loop (1 query) instead of once per row, eliminating
    the N+1 pattern in eligibility checking. match is already available
    per row from the outer JOIN, so eligibility re-querying it is skipped too.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    # Validate filter inputs
    roleKeyword = _validate_filter_text(roleKeyword, "roleKeyword")
    work_mode_filter = _validate_work_mode(workMode)
    status_filter = status  # frontend status enum (MATCHED/RESUME_READY/...) maps to match.status below, validated there if provided

    base_q = (
        select(RequirementConsultantMatch, Requirement, GeneratedResume)
        .join(Requirement, Requirement.id == RequirementConsultantMatch.requirement_id)
        .outerjoin(
            GeneratedResume,
            (GeneratedResume.requirement_id == RequirementConsultantMatch.requirement_id)
            & (GeneratedResume.consultant_id == RequirementConsultantMatch.consultant_id)
            & (GeneratedResume.is_final == True),
        )
    )
    filters = [
        RequirementConsultantMatch.consultant_id == consultant.id,
        # BUG FIX (consultant's own Requirements screen disagreed with
        # both Pending Applications and the admin Requirements screen for
        # the exact same consultant): this query had no status filter at
        # all — every RequirementConsultantMatch row ever created for
        # this consultant was included, and
        # _match_status_to_consultant_requirement_status() below has no
        # case for NOT_ELIGIBLE, so a requirement the engine explicitly
        # disqualified them from silently fell through to its default and
        # displayed as "MATCHED" anyway. Excluding NOT_ELIGIBLE here.
        RequirementConsultantMatch.status.in_(["MATCHING", "APPLIED", "REJECTED"]),
    ]
    # SE-9: list only what this consultant may open and apply to. Private
    # requirements of recruiters they are not assigned to are left out.
    from account_mode import load_account_modes, public_or_own_clause
    from permission_service import own_private_mailboxes
    filters.append(public_or_own_clause(
        Requirement.mode, Requirement.account_email, await load_account_modes(db),
        sorted(await own_private_mailboxes(db, current_user)),
    ))
    if roleKeyword:
        filters.append(Requirement.role.ilike(f"%{roleKeyword}%"))
    if search:
        search_term = f"%{search}%"
        filters.append(or_(
            Requirement.role.ilike(search_term),
            Requirement.vendor_email.ilike(search_term)
        ))
    if work_mode_filter:
        filters.append(Requirement.work_mode == work_mode_filter)
    # BUG FIX ("consultant clicks 'Matched' filter, gets wrong/incomplete
    # results"): the status filter used to run in a Python loop AFTER
    # pagination — filtering rows already limited to one page, using a
    # `total` count that was computed with no status filter at all. A
    # consultant with matches scattered across several pages would see
    # a different, incomplete "Matched" subset depending on which page
    # they happened to be on, against a total/page-count that didn't
    # match what was actually shown. Moved into the SQL WHERE clause,
    # same as the count and pagination, so filtering happens on the
    # full result set before either is computed — reversing
    # _match_status_to_consultant_requirement_status()'s own mapping.
    if status_filter == "MATCHED":
        filters.append(RequirementConsultantMatch.status == "MATCHING")
        filters.append(or_(
            RequirementConsultantMatch.resume_status.is_(None),
            RequirementConsultantMatch.resume_status.notin_(["RESUME_GENERATED", "READY_TO_APPLY"]),
        ))
    elif status_filter == "RESUME_READY":
        filters.append(RequirementConsultantMatch.status == "MATCHING")
        filters.append(RequirementConsultantMatch.resume_status.in_(["RESUME_GENERATED", "READY_TO_APPLY"]))
    elif status_filter == "APPLIED":
        filters.append(RequirementConsultantMatch.status == "APPLIED")
    elif status_filter == "NEEDS_REVIEW":
        filters.append(RequirementConsultantMatch.status == "REJECTED")

    base_q = base_q.where(and_(*filters))

    count_q = (
        select(func.count(RequirementConsultantMatch.id))
        .select_from(RequirementConsultantMatch)
        .join(Requirement, Requirement.id == RequirementConsultantMatch.requirement_id)
        .where(and_(*filters))
    )
    total = (await db.execute(count_q)).scalar_one()

    results = (
        await db.execute(
            base_q.order_by(Requirement.received_date.desc().nullslast())
            .offset((page - 1) * pageSize)
            .limit(pageSize)
        )
    ).all()

    # Batch-load: which requirement_ids has this consultant already SENT an
    # application for, and when? One query for the whole page instead of two.
    page_requirement_ids = [req.id for _, req, _ in results]
    sent_application_req_ids: set[int] = set()
    sent_at_by_req: dict[int, str] = {}
    if page_requirement_ids:
        sent_at_rows = (await db.execute(
            select(Application.requirement_id, Application.sent_at).where(
                Application.consultant_id == consultant.id,
                Application.requirement_id.in_(page_requirement_ids),
                Application.status == "SENT",
            )
        )).all()
        sent_application_req_ids = {rid for rid, _ in sent_at_rows}
        sent_at_by_req = {rid: sent_at.isoformat() if sent_at else None for rid, sent_at in sent_at_rows}

    # Batch-load manually-authored resumes for JD-less requirements — the
    # tailored GeneratedResume pipeline needs a real job_description to
    # tailor against, so requirements without one are satisfied by a
    # Resume the consultant wrote themselves via the custom-resume flow,
    # linked back here via Resume.requirement_id.
    manual_resume_by_req: dict[int, "Resume"] = {}
    if page_requirement_ids:
        from models import Resume
        manual_rows = (await db.execute(
            select(Resume).where(
                Resume.user_id == current_user.id,
                Resume.requirement_id.in_(page_requirement_ids),
                Resume.status == "completed",
                Resume.deleted_at.is_(None),  # BE-7
            )
        )).scalars().all()
        for r in manual_rows:
            manual_resume_by_req[r.requirement_id] = r

    rows: List[ConsultantRequirementResponse] = []
    for match, req, resume in results:
        frontend_status = _match_status_to_consultant_requirement_status(match.status, match.resume_status)
        # status filtering now happens in SQL, above — every row that
        # reaches this loop already passed the filter.

        already_applied = req.id in sent_application_req_ids
        resume_generated = bool(resume and resume.generation_status == "COMPLETED")
        has_job_description = bool(req.job_description and req.job_description.strip())
        # BUG FIX: this used to hide an already-created manual resume the
        # moment a JD later appeared on the requirement (e.g. an admin
        # edits it, or a reparse finds one) — the consultant's completed
        # work would vanish and Apply would re-lock. Once a manual resume
        # exists for this requirement, it stays valid regardless of the
        # requirement's current JD state; has_job_description should only
        # decide which "Generate" button to offer when NO resume exists
        # at all yet, never whether an existing one is hidden.
        manual_resume = manual_resume_by_req.get(req.id)

        if resume_generated:
            resume_dto = ResumeInfoDTO(
                generated=True,
                viewUrl=f"/api/consultant/requirements/{req.id}/resume",
                downloadPdfUrl=resume.pdf_url,
                downloadDocxUrl=f"/api/consultant/requirements/{req.id}/resume/download/docx",
                atsScore=float(resume.ats_score) if resume.ats_score is not None else None,
                sourceType="generated",
                resumeId=None,
            )
        elif manual_resume:
            resume_dto = ResumeInfoDTO(
                generated=True,
                viewUrl=f"/api/resume/{manual_resume.id}",
                downloadPdfUrl=f"/api/resume/{manual_resume.id}/download/file",
                downloadDocxUrl=f"/api/resume/{manual_resume.id}/download/file/docx",
                # Deliberately always null, even though Resume.ats_score may
                # have a real computed value. This is the whole point of the
                # no-JD manual flow — there's no real job description to
                # meaningfully score against, so holding it to the same >=80
                # bar as an auto-tailored resume would strand consultants on
                # "Resume Not Ready" for doing exactly what was asked of
                # them. The Apply gate already treats null as "not scored,
                # don't block" (see ApplyButton.tsx resolveApplyState).
                atsScore=None,
                sourceType="manual",
                resumeId=str(manual_resume.id),
            )
        else:
            resume_dto = ResumeInfoDTO(generated=False)

        rows.append(ConsultantRequirementResponse(
            id=str(req.id),
            role=req.role,
            vendor=req.vendor or "Unknown Vendor",
            client=req.client or "Unknown Client",
            location=req.location or "Not Specified",
            workMode=_work_mode_for_consultant(req.work_mode),
            employmentTypes=_employment_types_for_consultant(req.employment_types),
            matchScore=float(match.match_score),
            status=frontend_status,
            resume=resume_dto,
            vendorEmail=req.vendor_email,
            assignmentExists=True,
            appliedAt=sent_at_by_req.get(req.id),
            skills=_coerce_skills_list((req.parsed_fields or {}).get("skills")),
            experience=(req.parsed_fields or {}).get("experience") or None,
            hasJobDescription=has_job_description,
        ))

    return ConsultantRequirementsListResponse(
        data=rows, total=total, page=page, pageSize=pageSize,
    )


@router.post(
    "/api/consultant/requirements/{requirement_id}/apply",
    response_model=ApplyResponse,
    summary="Submit application — runs 6 eligibility checks",
    tags=["Phase5 - Consultant Dashboard"],
)
async def apply_to_requirement(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Consultant submits application for a requirement.
    Runs all 6 Phase 5 eligibility checks before creating the Application record.
    Broadcasts 'application_updated' WebSocket event on success.

    PERFORMANCE: consultant is loaded once and passed to the eligibility
    check; the match lookup needed for eligibility is reused for the
    match-status update below instead of being queried twice.
    """
    _require_role(current_user, "CONSULTANT")

    req = await _validate_requirement_id_exists(db, requirement_id)
    from permission_service import assert_requirement_visible
    await assert_requirement_visible(db, current_user, req)  # SE-9
    consultant = await _get_consultant_for_user(db, current_user)

    match = (await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.requirement_id == requirement_id,
            RequirementConsultantMatch.consultant_id == consultant.id,
        )
    )).scalars().first()

    can_apply, reason = await _check_apply_eligibility(
        db, current_user, req,
        preloaded_consultant=consultant,
        preloaded_match=match,
    )
    if not can_apply:
        raise HTTPException(status_code=400, detail=reason)

    # Get latest final resume
    resume = (await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )).scalars().first()

    # BUG FIX: this endpoint previously only ever created an Application
    # row with status="SENT" and a WebSocket broadcast — it never sent an
    # actual email through Gmail at all. Every consultant clicking Apply
    # through THIS endpoint got a confident "Application submitted to
    # ..." success message while the vendor received nothing, with no
    # error anywhere to show anything had gone wrong (because nothing
    # technically errored — the code just never tried to send in the
    # first place). Now builds and sends a real email through the same
    # infrastructure email_queue.py's send-now endpoint uses (signature,
    # HTML body with company banner, resume attachment, Gmail token
    # resolution, real filename), instead of maintaining a second,
    # diverging "apply" implementation that only pretends to send.
    from models import EmailQueue
    from email_queue import (
        EMAIL_ATTACHMENT_S3_PREFIX, _assert_not_already_applied, add_open_email, calculate_next_scheduled_at,
    )
    from email_template import build_application_email, resolve_sender_fields
    from pathlib import Path
    import uuid as _uuid

    # A send still waiting in the queue counts as applied too.
    already_applied = "You have already applied to this requirement."
    await _assert_not_already_applied(db, requirement_id, consultant.id, detail=already_applied)

    sender = resolve_sender_fields(current_user, consultant)
    email_content = build_application_email(
        vendor_contact_name=None,
        role=req.role,
        consultant_name=consultant.full_name or "",
        consultant_email=consultant.email or "",
        consultant_phone=consultant.phone,
        primary_skills=consultant.primary_skills,
        **sender,
    )

    # Resolve the generated resume's actual bytes and place them where
    # process_single_email_queue_item's existing attachment resolution
    # logic already looks (a bare filename under UPLOAD_DIR, i.e.
    # /tmp/email_attachments/ — see original_filename_from_ref/
    # EMAIL_ATTACHMENT_S3_PREFIX in email_queue.py). GeneratedResume.pdf_path
    # is NOT in that ref format itself — it's whatever local temp path
    # (or, once that's cleaned up, S3 key) the generation pipeline used —
    # so it can't be passed through as-is; same local-then-S3 fallback
    # phase7.py already uses for this identical scenario.
    attachment_refs = None
    # BUG FIX: this only ever looked up a tailored GeneratedResume
    # (is_final=True for this requirement) — when a consultant applies
    # using their BASE resume instead (no tailored resume generated for
    # this requirement), `resume` is None here and attachment_refs stayed
    # None the whole way through, so the email queue item was created
    # with NO attachment at all. Nothing errored (silently missing, not
    # corrupt), which is why it could look like "sometimes there's an
    # attachment and sometimes there isn't" depending on whether a
    # tailored resume happened to exist. Fall back to the consultant's
    # base resume — same local-vs-Spaces resolution
    # resume_router.py's download_base_resume already uses.
    resume_filename = None
    resume_source_path = None
    if resume and resume.docx_path:
        resume_source_path = resume.docx_path
        # GeneratedResume.filename is always built with a .pdf extension
        # (see phase6.py's _build_resume_filename) regardless of which
        # file is actually being attached — swap it to .docx here since
        # we're sending the DOCX, not the PDF, or the attachment's real
        # bytes wouldn't match the extension in its own filename.
        base_name = resume.filename or f"Resume_{resume.id}.pdf"
        resume_filename = Path(base_name).stem + ".docx"
    elif consultant.base_resume_file_path:
        # SAME FONT FIX: rebuild an old-font base file before attaching.
        from resume_router import _ensure_base_resume_style
        await _ensure_base_resume_style(db, consultant)
        resume_source_path = consultant.base_resume_file_path
        resume_filename = Path(consultant.base_resume_file_path).name

    if resume_source_path:
        await db.commit()  # BE-5: free the database before the storage calls
        body_bytes = None
        if Path(resume_source_path).exists():
            with open(resume_source_path, "rb") as f:
                body_bytes = f.read()
        else:
            from s3_service import download_file_from_s3
            body_bytes, _ = await asyncio.to_thread(download_file_from_s3, resume_source_path)

        if body_bytes:
            safe_name = "".join(
                c for c in (resume_filename or "Resume.pdf")
                if c.isalnum() or c in " -_."
            ).strip() or "Resume.pdf"
            unique_name = f"{_uuid.uuid4()}__{safe_name}"
            # S3-ONLY FIX: store the attachment in Spaces, not /tmp.
            import io as _io
            from s3_service import upload_file_to_s3
            s3_ref = f"{EMAIL_ATTACHMENT_S3_PREFIX}{unique_name}"
            if not await asyncio.to_thread(upload_file_to_s3, _io.BytesIO(body_bytes), s3_ref, "application/octet-stream"):
                raise HTTPException(status_code=502, detail="Could not store the resume attachment. Please try again.")
            attachment_refs = [s3_ref]
        else:
            # Resume exists but its bytes can't be found anywhere —
            # fail loudly instead of silently sending without it.
            raise HTTPException(
                status_code=502,
                detail="Could not retrieve the resume file to attach. Please check your resume and try again.",
            )

    # Checked again, now holding the lock until the commit below: storing the
    # resume ended the transaction, and a second click may have queued it.
    await _assert_not_already_applied(db, requirement_id, consultant.id, detail=already_applied)
    scheduled_at = await calculate_next_scheduled_at(db, consultant.email or "")
    queue_item = EmailQueue(
        consultant_id=consultant.id,
        requirement_id=requirement_id,
        from_email=consultant.email or "",
        to_email=req.vendor_email or "",
        cc_email=None,
        subject=email_content["subject"],
        content=email_content["body"],
        html_content=email_content["html_body"],
        attachments=attachment_refs,
        status="QUEUED",
        sent_by_user_id=current_user.id,
        scheduled_at=scheduled_at,
    )
    await add_open_email(db, queue_item, detail=already_applied)

    app = (await db.execute(
        select(Application).where(
            Application.consultant_id == consultant.id,
            Application.requirement_id == requirement_id,
        )
    )).scalars().first()
    if app:
        app.status = "PENDING"
        app.vendor_email = req.vendor_email
        app.cc_email = None
        app.email_subject = email_content["subject"]
        app.email_body_preview = (email_content["body"] or "")[:500]
        app.applied_at = datetime.now(timezone.utc)
        app.recruiter_id = current_user.id
        if attachment_refs:
            app.resume_attachment_path = attachment_refs[0]
            app.attachments_sent = attachment_refs
    else:
        app = Application(
            consultant_id=consultant.id,
            requirement_id=requirement_id,
            status="PENDING",
            vendor_email=req.vendor_email,
            cc_email=None,
            email_subject=email_content["subject"],
            email_body_preview=(email_content["body"] or "")[:500],
            applied_at=datetime.now(timezone.utc),
            recruiter_id=current_user.id,
            resume_attachment_path=attachment_refs[0] if attachment_refs else None,
            attachments_sent=attachment_refs,
        )
        db.add(app)

    # Update match status — reuses the match object already fetched above,
    # no second lookup needed.
    if match:
        match.status = "APPLIED"

    await db.commit()
    await db.refresh(app)

    # Broadcast WebSocket event
    await _broadcast_event("application_updated", {
        "application_id": str(app.id),
        "requirement_id": str(requirement_id),
        "consultant_id": str(consultant.id),
        "status": "PENDING",
    })

    return ApplyResponse(
        success=True,
        message=f"Application queued for {req.vendor_email}",
        application_id=str(app.id),
    )


@router.get(
    "/api/consultant/applications",
    response_model=PaginatedApplicationHistory,
    summary="Consultant's own application history",
    tags=["Phase5 - Consultant Dashboard"],
)
async def get_consultant_applications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    # Consultants see every application made for them — sent by
    # themselves or by a recruiter/admin on their behalf.
    filters = [Application.consultant_id == consultant.id]
    # One or more statuses (multi-select dropdown), see _status_in.
    # Added after the status counts below, which ignore the status filter.
    status_clause = _status_in(Application.status, status) if status and status.strip() else None
    # Tracker filters: search by role / client, and "last N days".
    if search and search.strip():
        like = f"%{search.strip()}%"
        filters.append(or_(Requirement.role.ilike(like), Requirement.client.ilike(like)))
    # Date range (ISO timestamps, same style as the Reporting page).
    def _parse_dt(v: Optional[str]):
        if not v:
            return None
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format")
    _from, _to = _parse_dt(date_from), _parse_dt(date_to)
    if _from:
        filters.append(Application.created_at >= _from)
    if _to:
        filters.append(Application.created_at <= _to)

    # Status counts for the dropdown: every filter except status.
    _by_status = {
        (st or "").upper(): n
        for st, n in (await db.execute(
            select(Application.status, func.count(Application.id))
            .join(Requirement, Requirement.id == Application.requirement_id)
            .where(and_(*filters))
            .group_by(Application.status)
        )).all()
    }
    status_counts = {
        "ALL": sum(_by_status.values()),
        "SENT": _by_status.get("SENT", 0),
        "PENDING": _by_status.get("PENDING", 0),
        "FAILED": _by_status.get("FAILED", 0) + _by_status.get("QUEUED", 0),
    }
    if status_clause is not None:
        filters.append(status_clause)

    total = (await db.execute(
        select(func.count(Application.id))
        .join(Requirement, Requirement.id == Application.requirement_id)
        .where(and_(*filters))
    )).scalar_one()

    results = (await db.execute(
        select(Application, Requirement, GeneratedResume, User)
        .join(Requirement, Requirement.id == Application.requirement_id)
        .outerjoin(GeneratedResume, GeneratedResume.id == Application.generated_resume_id)
        .outerjoin(User, User.id == Application.recruiter_id)
        .where(and_(*filters))
        .order_by(Application.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all()

    from permission_service import open_application_pairs
    open_pairs = await open_application_pairs(db, [(app.requirement_id, app.consultant_id) for app, *_ in results if app.status == "FAILED"])
    rows = []
    for app, req, resume, sender in results:
        if resume and resume.filename:
            resume_filename = resume.filename
        elif app.resume_attachment_path:
            # BUG FIX: raw os.path.basename() returned the stored
            # reference unchanged (e.g. "f32a0912-...__agfgr.pdf") — the
            # UUID prefix was never stripped off here, so the table
            # showed the meaningless internal storage key instead of the
            # real filename someone actually uploaded. Same recovery
            # function the download endpoint (phase7.py) already uses.
            from email_queue import original_filename_from_ref
            resume_filename = original_filename_from_ref(app.resume_attachment_path)
        else:
            resume_filename = None

        rows.append(ApplicationHistoryRow(
            application_id=str(app.id),
            requirement_id=str(req.id),
            role=req.role,
            vendor=req.vendor,
            vendor_email=app.vendor_email,
            application_status=app.status,
            sent_at=(app.sent_at or app.created_at).isoformat(),
            resume_url=resume.pdf_url if resume else None,
            resume_id=str(app.generated_resume_id) if app.generated_resume_id else None,
            resume_available=bool(app.generated_resume_id or app.resume_attachment_path),
            ats_score=float(resume.ats_score) if resume and resume.ats_score else None,
            client=req.client,
            gmail_message_id=app.gmail_message_id,
            sent_by_name=sender.full_name if sender else consultant.full_name,
            sent_by_role=sender.role if sender else "CONSULTANT",
            resume_filename=resume_filename,
            error_message=app.error_message if app.status == "FAILED" else None,
            retry_open=app.status != "FAILED" or (app.requirement_id, app.consultant_id) in open_pairs,
        ))

    return PaginatedApplicationHistory(
        data=rows, total=total, page=page,
        page_size=page_size,
        total_pages=math.ceil(total / page_size) if total else 1,
        status_counts=status_counts,
    )