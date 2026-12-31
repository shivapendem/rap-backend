# phase7.py
# ---------------------------------------------------------------------------
# Phase 7 — Consultant Gmail OAuth + Application Send Flow
#
# Follows the same router pattern as phase2.py–phase6.py.
# Reuses existing auth.py (get_current_user), database.py (get_db),
# and the EXISTING Application/Consultant/Requirement models — does not
# duplicate or replace anything from earlier phases.
#
# NOTE: uses status="SENT" (not "APPLIED") to stay compatible with the
# existing Application.VALID_STATUSES and Phase 5 dashboard logic.
# ---------------------------------------------------------------------------

import os
import math
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func

from database import get_db
from auth import get_current_user
from models import (
    User,
    Consultant,
    RecruiterConsultant,
    Requirement,
    Application,
    ConsultantEmailToken,
    GeneratedResume,
)

router = APIRouter()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Signature sender resolution
# ---------------------------------------------------------------------------
# Delegates to email_template.resolve_sender_fields, which email_queue.py's
# send_email_now (the ACTUAL live endpoint the Apply buttons on Pending
# Applications/Requirements hit) also uses — see the comment there. Kept
# as a thin wrapper here so nothing else in this file has to change.
def _sender_fields(current_user: User, consultant: Consultant) -> dict:
    from email_template import resolve_sender_fields
    return resolve_sender_fields(current_user, consultant)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class EmailPreviewRequest(BaseModel):
    requirement_id: int
    consultant_id: Optional[int] = None


class EmailPreviewResponse(BaseModel):
    subject: str
    body: str
    # Rich HTML version of `body` with the sender's full signature card
    # (name, title, LinkedIn, contact block, company footer) — this is
    # what actually gets sent; `body` remains the plain-text fallback and
    # what the preview UI shows/lets you edit.
    html_body: Optional[str] = None
    to_email: Optional[str] = None
    cc_email: Optional[str] = None
    consultant_name: str
    consultant_email: str
    requirement_role: str
    # BUG FIX: previously missing — confirm-send needs the consultant's
    # actual generated resume for this requirement (id + real ATS score) to
    # send along, and the frontend had nothing to forward, so every
    # confirm-send silently defaulted ats_score to 0 (always failing the
    # server-side >=80 gate) and generated_resume_id to None (no attachment
    # ever sent). Populated from the current is_final GeneratedResume below.
    generated_resume_id: Optional[int] = None
    ats_score: Optional[float] = None
    attachment_filename: Optional[str] = None


class ConfirmSendRequest(BaseModel):
    requirement_id: int
    consultant_id: Optional[int] = None
    generated_resume_id: Optional[int] = None
    ats_score: Optional[float] = None


class ConfirmSendResponse(BaseModel):
    success: bool
    application_id: Optional[int] = None
    gmail_message_id: Optional[str] = None
    message: str


class ApplicationResponse(BaseModel):
    model_config = {"from_attributes": True}
    id: str
    requirement_id: Optional[str] = None
    consultant_id: Optional[str] = None
    recruiter_id: Optional[str] = None
    vendor_email: Optional[str] = None
    cc_email: Optional[str] = None
    gmail_message_id: Optional[str] = None
    email_subject: Optional[str] = None
    email_body_preview: Optional[str] = None
    status: str
    ats_score_at_send: Optional[float] = None
    sent_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    @classmethod
    def from_orm_obj(cls, app: Application) -> "ApplicationResponse":
        return cls(
            id=str(app.id),
            requirement_id=str(app.requirement_id) if app.requirement_id else None,
            consultant_id=str(app.consultant_id) if app.consultant_id else None,
            recruiter_id=str(app.recruiter_id) if app.recruiter_id else None,
            vendor_email=app.vendor_email,
            cc_email=app.cc_email,
            gmail_message_id=app.gmail_message_id,
            email_subject=app.email_subject,
            email_body_preview=app.email_body_preview,
            status=app.status,
            ats_score_at_send=float(app.ats_score_at_send) if app.ats_score_at_send else None,
            sent_at=app.sent_at,
            created_at=app.created_at,
        )


class ApplicationStatusUpdateRequest(BaseModel):
    status: str = Field(..., description="New status for the application")


class PaginatedApplications(BaseModel):
    data: List[ApplicationResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


# ---------------------------------------------------------------------------
# Task 2 & 3: Email Preview + Confirm Send
# ---------------------------------------------------------------------------

@router.post("/applications/preview", response_model=EmailPreviewResponse)
async def get_email_preview(
    request: EmailPreviewRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate email preview before sending."""
    from email_template import build_application_email
    from permission_service import (
        assert_requirement_visible, resolve_apply_consultant, get_sales_recruiter_email,
    )

    consultant = await resolve_apply_consultant(db, current_user, request.consultant_id)

    result = await db.execute(select(Requirement).where(Requirement.id == request.requirement_id))
    requirement = result.scalars().first()
    if not requirement:
        raise HTTPException(status_code=404, detail="Requirement not found.")
    await assert_requirement_visible(db, current_user, requirement)  # SE-9

    cc_email = current_user.email
    if current_user.role == "CONSULTANT":
        recruiter_email = await get_sales_recruiter_email(db, consultant)
        if recruiter_email:
            cc_email = recruiter_email
    elif current_user.role in ("ADMIN", "RECRUITER"):
        recruiter_email = await get_sales_recruiter_email(db, consultant)
        if recruiter_email and recruiter_email.lower() != (current_user.email or "").lower():
            cc_email = f"{current_user.email}, {recruiter_email}"

    email_content = build_application_email(
        vendor_contact_name=requirement.vendor_contact,
        role=requirement.role,
        consultant_name=consultant.full_name or "",
        consultant_email=consultant.email or "",
        consultant_phone=consultant.phone,
        primary_skills=consultant.primary_skills,
        **_sender_fields(current_user, consultant),
        for_preview=True,
    )

    # BUG FIX: preview previously returned nothing about the generated
    # resume — confirm-send needs its id (to attach) and real ats_score
    # (for the server-side >=80 re-check). Same is_final lookup pattern
    # phase6.py uses for the consultant-side download/history endpoints.
    generated_resume_result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == request.requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated_resume = generated_resume_result.scalars().first()

    return EmailPreviewResponse(
        subject=email_content["subject"],
        body=email_content["body"],
        html_body=email_content["html_body"],
        to_email=requirement.vendor_email,
        cc_email=cc_email or None,
        consultant_name=consultant.full_name or "",
        consultant_email=consultant.email or "",
        requirement_role=requirement.role,
        generated_resume_id=generated_resume.id if generated_resume else None,
        ats_score=float(generated_resume.ats_score) if generated_resume and generated_resume.ats_score is not None else None,
        attachment_filename=generated_resume.filename if generated_resume else None,
    )


@router.post("/applications/confirm-send", response_model=ConfirmSendResponse)
async def confirm_send(
    request: ConfirmSendRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Main confirm-send endpoint.
    Validates permissions → checks ATS → prevents duplicates
    → builds email → queues in EmailQueue → records PENDING application.
    """
    from permission_service import (
        assert_can_apply_to,
        resolve_apply_consultant,
        check_duplicate_application,
        get_sales_recruiter_email,
    )
    from email_template import build_application_email
    from email_queue import (
        EMAIL_ATTACHMENT_S3_PREFIX, _assert_not_already_applied, add_open_email, calculate_next_scheduled_at,
    )
    from models import EmailQueue, RequirementConsultantMatch
    import asyncio
    import io as _io
    import uuid as _uuid

    # BE-12: kept as a plain number, because the rollback in the error handler
    # expires the ORM object and reading it there raised a second error.
    cons_id = None

    try:
        consultant = await resolve_apply_consultant(db, current_user, request.consultant_id)
        cons_id = consultant.id
        await assert_can_apply_to(db, current_user, request.requirement_id, consultant.id)  # SE-9 + application window

        # BUG FIX ("inactive user — restrict application send"): nothing
        # stopped an application from being sent for a consultant marked
        # Inactive — from either the Pending Applications (match-based
        # apply) or Requirements (direct apply) flow, since both route
        # through this same endpoint. Block it here so it's enforced
        # regardless of which frontend entry point was used.
        if consultant.status == "INACTIVE":
            raise HTTPException(
                status_code=400,
                detail=f"{consultant.full_name or 'This consultant'} is marked Inactive — "
                       f"applications can't be sent on their behalf until they're reactivated.",
            )

        # Applications can only be sent for a candidate whose profile is 100%
        # complete (same rule as the email-queue endpoints). 400 so the preview
        # page shows it in its normal "Send Failed" box with this message.
        from email_queue import _profile_block, _notify_profile_incomplete
        _pc = await _profile_block(db, consultant)
        if _pc is not None:
            from phase3 import profile_incomplete_message
            await _notify_profile_incomplete(db, consultant, current_user, _pc[0], _pc[1])
            raise HTTPException(
                status_code=400,
                detail=profile_incomplete_message(consultant.full_name, _pc[0], _pc[1]),
            )

        if not request.generated_resume_id:
            raise HTTPException(
                status_code=400,
                detail="A generated resume is required before sending.",
            )

        resume_result = await db.execute(
            select(GeneratedResume).where(
                GeneratedResume.id == request.generated_resume_id,
                GeneratedResume.consultant_id == consultant.id,
            )
        )
        selected_resume = resume_result.scalars().first()
        if not selected_resume:
            raise HTTPException(
                status_code=404,
                detail="Generated resume not found for this consultant.",
            )

        ats_score = float(selected_resume.ats_score) if selected_resume.ats_score is not None else 0
        if ats_score < 80:
            raise HTTPException(
                status_code=400,
                detail=f"ATS score {ats_score} is below minimum 80. Please improve resume first.",
            )

        await check_duplicate_application(db, request.requirement_id, consultant.id)

        token_res = await db.execute(select(ConsultantEmailToken).where(ConsultantEmailToken.consultant_id == consultant.id))
        token = token_res.scalars().first()
        if token and getattr(token, "is_active", True) is False:
            # Consultant is logged out or inactive — Gmail access is paused.
            from gmail_status_sync import GMAIL_PAUSED_MESSAGE
            raise HTTPException(status_code=403, detail=GMAIL_PAUSED_MESSAGE)
        if token and not token.send_permission_granted:
            raise HTTPException(
                status_code=403,
                detail="Gmail send permission not granted. Please reconnect Gmail and "
                       "make sure to allow the 'Send email on your behalf' permission.",
            )

        result = await db.execute(select(Requirement).where(Requirement.id == request.requirement_id))
        requirement = result.scalars().first()
        if not requirement:
            raise HTTPException(status_code=404, detail="Requirement not found.")

        cc_email = current_user.email
        if current_user.role == "CONSULTANT":
            recruiter_email = await get_sales_recruiter_email(db, consultant)
            if recruiter_email:
                cc_email = recruiter_email
        elif current_user.role in ("ADMIN", "RECRUITER"):
            recruiter_email = await get_sales_recruiter_email(db, consultant)
            if recruiter_email and recruiter_email.lower() != (current_user.email or "").lower():
                cc_email = f"{current_user.email}, {recruiter_email}"

        email_content = build_application_email(
            vendor_contact_name=requirement.vendor_contact,
            role=requirement.role,
            consultant_name=consultant.full_name or "",
            consultant_email=consultant.email or "",
            consultant_phone=consultant.phone,
            primary_skills=consultant.primary_skills,
            **_sender_fields(current_user, consultant),
        )

        from_email = (token.email_address if token and token.email_address else consultant.email) or ""

        attachment_refs = None
        resume_source_path = None
        resume_display_name = None
        if selected_resume and selected_resume.docx_path:
            resume_source_path = selected_resume.docx_path
            base_name = selected_resume.filename or f"Resume_{selected_resume.id}.pdf"
            resume_display_name = Path(base_name).stem + ".docx"
        if resume_source_path is None and consultant.base_resume_file_path:
            from resume_router import _ensure_base_resume_style
            await _ensure_base_resume_style(db, consultant)
            resume_source_path = consultant.base_resume_file_path
            resume_display_name = Path(consultant.base_resume_file_path).name

        if resume_source_path:
            await db.commit()
            try:
                body_bytes = None
                if Path(resume_source_path).exists():
                    with open(resume_source_path, "rb") as f:
                        body_bytes = f.read()
                else:
                    from s3_service import download_file_from_s3
                    body_bytes, _ = await asyncio.to_thread(download_file_from_s3, resume_source_path)
                if body_bytes:
                    safe_title = "".join(
                        c for c in (resume_display_name or "Resume.pdf")
                        if c.isalnum() or c in " -_."
                    ).strip() or "Resume.pdf"
                    unique_name = f"{_uuid.uuid4()}__{safe_title}"
                    from s3_service import upload_file_to_s3
                    s3_ref = f"{EMAIL_ATTACHMENT_S3_PREFIX}{unique_name}"
                    if await asyncio.to_thread(upload_file_to_s3, _io.BytesIO(body_bytes), s3_ref, "application/octet-stream"):
                        attachment_refs = [s3_ref]
            except Exception as attach_err:
                print(f"[confirm_send] resume attach FAILED for path={resume_source_path}: {attach_err}")
                from error_logger import log_db_error
                await log_db_error(
                    stage="confirm_send_resume_attach",
                    error=attach_err,
                    source_type="resume",
                    source_id=request.generated_resume_id,
                )

        # Checked again here, with a lock: the file calls above ended the
        # transaction, and a second click may have queued it meanwhile.
        await _assert_not_already_applied(
            db, request.requirement_id, consultant.id, consultant.full_name
        )
        scheduled_at = await calculate_next_scheduled_at(db, from_email)
        queue_item = EmailQueue(
            consultant_id=consultant.id,
            requirement_id=request.requirement_id,
            from_email=from_email,
            to_email=requirement.vendor_email or "",
            cc_email=cc_email or None,
            subject=email_content["subject"],
            content=email_content["body"],
            html_content=email_content["html_body"],
            attachments=attachment_refs,
            status="QUEUED",
            sent_by_user_id=current_user.id,
            scheduled_at=scheduled_at,
        )
        await add_open_email(db, queue_item)

        existing_app_res = await db.execute(
            select(Application).where(
                Application.consultant_id == consultant.id,
                Application.requirement_id == request.requirement_id,
            )
        )
        application = existing_app_res.scalars().first()
        if application:
            application.recruiter_id = current_user.id
            application.generated_resume_id = request.generated_resume_id
            application.ats_score_at_send = ats_score
            application.vendor_email = requirement.vendor_email
            application.cc_email = cc_email or None
            application.email_subject = email_content["subject"]
            application.email_body_preview = email_content["preview"]
            application.status = "PENDING"
            application.applied_at = datetime.now(timezone.utc)
            # BE-12: a retry must not keep the earlier attempt's failure.
            application.error_message = None
            application.sent_at = None
            if attachment_refs:
                application.resume_attachment_path = attachment_refs[0]
                application.attachments_sent = attachment_refs
        else:
            application = Application(
                requirement_id=request.requirement_id,
                consultant_id=consultant.id,
                recruiter_id=current_user.id,
                generated_resume_id=request.generated_resume_id,
                ats_score_at_send=ats_score,
                vendor_email=requirement.vendor_email,
                cc_email=cc_email or None,
                email_subject=email_content["subject"],
                email_body_preview=email_content["preview"],
                status="PENDING",
                applied_at=datetime.now(timezone.utc),
                resume_attachment_path=attachment_refs[0] if attachment_refs else None,
                attachments_sent=attachment_refs,
            )
            db.add(application)

        match_res = await db.execute(
            select(RequirementConsultantMatch).where(
                RequirementConsultantMatch.requirement_id == request.requirement_id,
                RequirementConsultantMatch.consultant_id == consultant.id,
            )
        )
        match = match_res.scalars().first()
        if match:
            match.status = "APPLIED"

        await db.commit()
        await db.refresh(application)

        return ConfirmSendResponse(
            success=True,
            application_id=application.id,
            gmail_message_id=None,
            message="Application queued successfully!",
        )

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        resolved_cons_id = cons_id
        from error_logger import log_db_error
        await log_db_error(
            stage="confirm_send",
            error=e,
            source_type="application",
            requirement_id=request.requirement_id,
            consultant_id=resolved_cons_id,
        )
        if resolved_cons_id is not None:
            try:
                # BE-12: if the email did reach the queue (the error came after
                # the save), the worker will send it, so it has not failed.
                queued_id = (await db.execute(
                    select(EmailQueue.id).where(
                        EmailQueue.requirement_id == request.requirement_id,
                        EmailQueue.consultant_id == resolved_cons_id,
                        EmailQueue.status.in_(("QUEUED", "PROCESSING", "SENDING", "SENT")),
                    ).limit(1)
                )).scalar_one_or_none()
                if queued_id is None:
                    existing_app = (await db.execute(
                        select(Application).where(
                            Application.requirement_id == request.requirement_id,
                            Application.consultant_id == resolved_cons_id,
                        )
                    )).scalars().first()
                    if existing_app:
                        if existing_app.status != "SENT":
                            existing_app.status = "FAILED"
                            existing_app.error_message = str(e)
                            existing_app.sent_at = datetime.now(timezone.utc)
                    else:
                        failed_app = Application(
                            requirement_id=request.requirement_id,
                            consultant_id=resolved_cons_id,
                            status="FAILED",
                            error_message=str(e),
                            sent_at=datetime.now(timezone.utc),
                        )
                        db.add(failed_app)
                    await db.commit()
            except Exception:
                await db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to send application: {str(e)}")


# ---------------------------------------------------------------------------
# Application History & Status APIs
# ---------------------------------------------------------------------------

@router.get("/applications/history", response_model=PaginatedApplications)
async def get_application_history(
    page: int = 1,
    page_size: int = 10,
    consultant_id: Optional[int] = None,
    requirement_id: Optional[int] = None,
    status: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get application history.
    - CONSULTANT sees only their own applications
    - RECRUITER sees applications for their assigned consultants
    - ADMIN sees all applications
    """
    # BE-13: keep the page size within limits.
    page = max(1, page)
    page_size = max(1, min(page_size, 200))

    query = select(Application)

    if current_user.role == "CONSULTANT":
        result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        consultant = result.scalars().first()
        if consultant:
            query = query.where(Application.consultant_id == consultant.id)
        else:
            return PaginatedApplications(data=[], total=0, page=page, page_size=page_size, total_pages=0)

    elif current_user.role == "RECRUITER":
        assigned = select(RecruiterConsultant.consultant_id).where(
            RecruiterConsultant.recruiter_id == current_user.id,
            RecruiterConsultant.is_active == True,
        )
        query = query.where(Application.consultant_id.in_(assigned))

    if consultant_id:
        query = query.where(Application.consultant_id == consultant_id)
    if requirement_id:
        query = query.where(Application.requirement_id == requirement_id)
    if status:
        query = query.where(Application.status == status)

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar_one()

    query = query.order_by(Application.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    apps = (await db.execute(query)).scalars().all()
    total_pages = math.ceil(total / page_size) if page_size > 0 else 0

    return PaginatedApplications(
        data=[ApplicationResponse.from_orm_obj(a) for a in apps],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


async def _assert_application_access(
    db: AsyncSession,
    current_user: User,
    app: Application,
    *,
    allow_consultant: bool = True,
) -> None:
    """Enforce role and ownership checks on Application endpoints."""
    if current_user.role == "ADMIN":
        return
    if current_user.role == "RECRUITER":
        rc_result = await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == app.consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )
        if not rc_result.scalars().first():
            raise HTTPException(status_code=403, detail="Not your consultant's application.")
        return
    if allow_consultant and current_user.role == "CONSULTANT":
        cons_result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        cons = cons_result.scalars().first()
        if not cons or cons.id != app.consultant_id:
            raise HTTPException(status_code=403, detail="Not your application.")
        return
    raise HTTPException(status_code=403, detail="Insufficient permissions for this application.")


@router.get("/applications/{application_id}", response_model=ApplicationResponse)
async def get_application(
    application_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get single application by ID."""
    result = await db.execute(select(Application).where(Application.id == application_id))
    app = result.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found.")
    await _assert_application_access(db, current_user, app, allow_consultant=True)
    return ApplicationResponse.from_orm_obj(app)


@router.patch("/applications/{application_id}/status")
async def update_application_status(
    application_id: int,
    request: ApplicationStatusUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update application status. Used by recruiters/admins to track progress."""
    if current_user.role not in ("ADMIN", "RECRUITER"):
        raise HTTPException(status_code=403, detail="Only admins and recruiters can update application status.")

    # NOTE: uses existing Application.VALID_STATUSES, not Phase 7's original set
    if request.status not in Application.VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of: {sorted(Application.VALID_STATUSES)}",
        )

    result = await db.execute(select(Application).where(Application.id == application_id))
    app = result.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found.")

    await _assert_application_access(db, current_user, app, allow_consultant=False)
    app.status = request.status
    await db.commit()
    return {"success": True, "message": f"Application status updated to {request.status}"}


@router.get("/recruiter/applications/email/{application_id}/preview")
async def get_application_email_preview(
    application_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get stored email preview for a sent application.

    BUG FIX: this never returned an `attachments` field at all, so the
    Email Preview modal (consultant, recruiter, and admin all share the
    same modal code) always rendered zero attachments no matter what was
    actually sent — the resume link and any extra files (cover letter,
    etc.) were completely invisible here even though they were sent.
    Also, only the first attachment was ever persisted anywhere
    (Application.resume_attachment_path) — now reads the full list from
    Application.attachments_sent, falling back to the single legacy
    field for older rows sent before that column existed.

    Access control: admin sees any; recruiter only if the consultant is
    currently assigned to them; consultant only their own — same rule
    already enforced on the sibling resume-download endpoint below.
    """
    import mimetypes
    from s3_service import get_s3_file_metadata
    from email_queue import EMAIL_ATTACHMENT_S3_PREFIX, original_filename_from_ref, safe_upload_path

    result = await db.execute(select(Application).where(Application.id == application_id))
    app = result.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found.")

    if current_user.role == "CONSULTANT":
        cons_result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        cons = cons_result.scalars().first()
        if not cons or cons.id != app.consultant_id:
            raise HTTPException(status_code=403, detail="Not your application.")
    elif current_user.role == "RECRUITER":
        rc_result = await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == app.consultant_id,
                # Unassign sets is_active = False rather than deleting the row.
                RecruiterConsultant.is_active == True,
            )
        )
        if not rc_result.scalars().first():
            raise HTTPException(status_code=403, detail="Not your consultant's application.")

    refs = app.attachments_sent or ([app.resume_attachment_path] if app.resume_attachment_path else [])

    attachments = []
    for ref in refs:
        if not ref:
            continue
        size_bytes, content_type = None, None
        local_path = safe_upload_path(ref)  # SE-1
        if ref.startswith(EMAIL_ATTACHMENT_S3_PREFIX):
            size_bytes, content_type = await asyncio.to_thread(get_s3_file_metadata, ref)
        elif local_path and os.path.exists(local_path):
            size_bytes = os.path.getsize(local_path)
            content_type = mimetypes.guess_type(local_path)[0]
        attachments.append({
            "filename": original_filename_from_ref(ref),
            "ref": ref,
            "mimeType": content_type or mimetypes.guess_type(ref)[0] or "application/octet-stream",
            "sizeBytes": size_bytes or 0,
        })

    return {
        "application_id": str(application_id),
        "email_subject": app.email_subject,
        "email_body_preview": app.email_body_preview,
        "vendor_email": app.vendor_email,
        "cc_email": app.cc_email,
        "status": app.status,
        "sent_at": app.sent_at,
        "attachments": attachments,
    }


@router.get("/applications/{application_id}/resume-download")
async def download_application_resume(
    application_id: int,
    # BUG FIX: this endpoint is used by TWO different frontend features —
    # admin/recruiter's "view" (which hands a presigned URL to Google's
    # Docs Viewer; Google's own servers fetch it, so browser CORS never
    # applies there) and the consultant's "download" button (which needs
    # real bytes in the browser, and DOES hit CORS against a presigned
    # URL, since this bucket has no CORS policy allowing direct browser
    # access). Rather than pick one behavior for both, force_stream lets
    # the download button explicitly ask for real bytes every time,
    # while the default (view) behavior is untouched.
    force_stream: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Stream the resume that was actually attached to a sent application.

    BUG FIX: the Applications Tracker's "Resume" column was a plain
    `<a href={resumePdfUrl}>` where resumePdfUrl was hardcoded to "" on
    the frontend (see applications.api.ts) — there was no backend field or
    endpoint to power it at all. Clicking an empty href triggers a full
    browser navigation to the current page, which the SPA router then
    treats like any other unauthenticated-looking navigation and bounces
    to login — that's the "navigates to login page" symptom, not an actual
    auth failure. This is a real authenticated download endpoint the
    frontend now calls via fetch/axios (so the Bearer token goes with the
    request) instead of a bare anchor tag.

    Access control: admin sees any; recruiter only if the consultant is
    currently assigned to them; consultant only their own.
    """
    from fastapi.responses import Response

    result = await db.execute(select(Application).where(Application.id == application_id))
    app = result.scalars().first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found.")
    if not app.generated_resume_id and not app.resume_attachment_path:
        raise HTTPException(status_code=404, detail="No resume was attached to this application.")

    if current_user.role == "CONSULTANT":
        cons_result = await db.execute(select(Consultant).where(Consultant.user_id == current_user.id))
        cons = cons_result.scalars().first()
        if not cons or cons.id != app.consultant_id:
            raise HTTPException(status_code=403, detail="Not your application.")
    elif current_user.role == "RECRUITER":
        rc_result = await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == app.consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )
        if not rc_result.scalars().first():
            raise HTTPException(status_code=403, detail="Consultant not assigned to you.")
    elif current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Insufficient permissions.")

    filename = f"Resume_{application_id}.pdf"
    local_path = None
    s3_key = None
    resume = None

    if app.generated_resume_id:
        resume_result = await db.execute(select(GeneratedResume).where(GeneratedResume.id == app.generated_resume_id))
        resume = resume_result.scalars().first()
        if resume and resume.pdf_path:
            if Path(resume.pdf_path).exists():
                local_path = resume.pdf_path
            else:
                s3_key = resume.pdf_path
            filename = resume.filename or filename

    # BUG FIX: applications sent via the email-queue/Apply-to-Requirement
    # flow never have a generated_resume_id — the attached file is only
    # referenced as a raw path/S3 key on the EmailQueue item, now mirrored
    # onto Application.resume_attachment_path. Same S3-key-vs-local-path
    # resolution the send pipeline itself uses (email_queue.py).
    if local_path is None and s3_key is None and app.resume_attachment_path:
        ref = app.resume_attachment_path
        from email_queue import EMAIL_ATTACHMENT_S3_PREFIX, safe_upload_path
        import os as _os
        # SE-1: only a storage key, or a file inside the upload folder.
        local_candidate = safe_upload_path(ref)
        if ref.startswith(EMAIL_ATTACHMENT_S3_PREFIX):
            s3_key = ref
        elif local_candidate and _os.path.exists(local_candidate):
            local_path = local_candidate
        from email_queue import original_filename_from_ref
        filename = original_filename_from_ref(ref) or filename

    # Resumes are DOCX-only now, so pdf_path above is only set on old rows. Not
    # used when a sent file is on record: the generated resume may have been
    # edited since, and must not pass for what was sent.
    if (
        local_path is None and s3_key is None and not app.resume_attachment_path
        and resume and resume.docx_path
    ):
        if Path(resume.docx_path).exists():
            local_path = resume.docx_path
        else:
            s3_key = resume.docx_path
        # GeneratedResume.filename ends in ".pdf" on older rows.
        filename = f"{Path(resume.filename or filename).stem}.docx"

    if local_path is None and s3_key is None:
        raise HTTPException(status_code=404, detail="Resume file could not be retrieved.")

    # BUG FIX: media_type was hardcoded to application/pdf regardless of
    # the actual file — a .docx attachment would download with a
    # Content-Type claiming it's a PDF, causing "Failed to load PDF
    # document" when a viewer tried to open it based on that header.
    import mimetypes
    guessed_type, _ = mimetypes.guess_type(filename)
    media_type = guessed_type or "application/octet-stream"

    # View shows the actual DOCX file — served directly, no PDF
    # conversion. A presigned URL is used when available (view path);
    # the Download button (force_stream=True) always streams real bytes
    # through this same-origin endpoint, since this bucket
    # (nyc3.digitaloceanspaces.com) has no CORS policy allowing a
    # presigned URL to be fetched directly by the browser.
    await db.commit()
    if s3_key:
        if not force_stream:
            from s3_service import generate_presigned_url
            presigned = generate_presigned_url(s3_key)
            if presigned:
                return {"url": presigned, "filename": filename, "mimeType": media_type}
        from s3_service import download_file_from_s3
        body_bytes, _ = await asyncio.to_thread(download_file_from_s3, s3_key)
    else:
        with open(local_path, "rb") as f:
            body_bytes = f.read()

        # BUG FIX ("view directly downloads instead of previewing" for a
        # local, pre-Spaces attachment): a local file has no presigned
        # URL to hand to Google's Docs Viewer, and a browser has no
        # built-in renderer for DOCX regardless of Content-Disposition,
        # so serving it as raw bytes here always just triggered a
        # download prompt — never an actual in-browser preview. Upload
        # it to Spaces on the fly (view path only — force_stream/the
        # real Download button still gets the untouched original bytes
        # below) so it gets a real presigned URL and goes through the
        # same viewer routing as an S3-stored resume.
        if not force_stream:
            from s3_service import generate_presigned_url, upload_file_to_s3
            import hashlib
            import io
            content_tag = hashlib.sha256(body_bytes).hexdigest()[:16]
            temp_s3_key = f"applications/{application_id}/view-temp/{content_tag}/{filename}"
            uploaded = await asyncio.to_thread(upload_file_to_s3, io.BytesIO(body_bytes), temp_s3_key, media_type)
            if uploaded:
                presigned = generate_presigned_url(temp_s3_key)
                if presigned:
                    return {"url": presigned, "filename": filename, "mimeType": media_type}
            # Upload failed for some reason — fall through and serve the
            # raw bytes below so viewing still degrades to a download
            # rather than breaking outright.

    if not body_bytes:
        raise HTTPException(status_code=404, detail="Resume file could not be retrieved.")

    return Response(
        content=body_bytes,
        media_type=media_type,
        # BUG FIX: was "attachment", which forces a browser save-dialog no
        # matter what the frontend does with the response. "inline" at
        # least lets natively-renderable types (pdf/image) open as a
        # plain viewer tab instead of always triggering a download.
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )