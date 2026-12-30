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

@router.post(
    "/api/consultant/resume/upload",
    response_model=ResumeUploadResponse,
    summary="Upload base resume — DOCX only, max 10 MB",
)
async def upload_resume(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    CONSULTANT role uploads their own resume.
    Extracts text and detects skills automatically.
    Replaces any previously stored resume.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    content_type = file.content_type or ""
    if content_type not in ALLOWED_RESUME_TYPES:
        raise HTTPException(400, f"Only DOCX (Word) files are accepted. Got: '{content_type}'")

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(400, "Uploaded file is empty")
    if len(file_bytes) > MAX_RESUME_BYTES:
        raise HTTPException(413, "File exceeds 10 MB limit")

    # SECURITY FIX: the checks above only look at the client-supplied
    # Content-Type header, which is trivially spoofable — any file could
    # be uploaded and stored under a .docx name/type as long as the
    # client claims the right header. A real .docx is a ZIP archive
    # (Office Open XML), so first check the actual ZIP magic bytes, then
    # confirm python-docx can genuinely open it as a Word document.
    # BEHAVIOR NOTE: previously, a corrupt/fake file would silently
    # "succeed" here and only fail later inside _extract_resume_text's
    # best-effort try/except (swallowed, producing blank extracted text
    # with no error shown) — so this also surfaces a real error to the
    # consultant instead of silently storing a broken resume.
    if not file_bytes.startswith(b"PK\x03\x04"):
        raise HTTPException(400, "File does not appear to be a valid DOCX (Word) document.")
    try:
        from docx import Document
        await asyncio.to_thread(Document, io.BytesIO(file_bytes))
    except Exception:
        raise HTTPException(400, "File does not appear to be a valid DOCX (Word) document.")

    # Release read transaction before S3 upload/delete.
    await db.commit()

    # BE-9: the old file is removed only after the new one is stored and saved.
    old_file_path = consultant.base_resume_file_path

    # Store file
    file_path = await asyncio.to_thread(
        _save_resume_file, file_bytes, consultant.id, file.filename or "resume", content_type
    )

    # Extract text (best-effort — never fail the upload)
    extracted_text = await asyncio.to_thread(_extract_resume_text, file_bytes, content_type)

    # Detect and merge skills
    detected = _detect_skills(extracted_text)
    if detected:
        existing = [s.strip() for s in (consultant.primary_skills or "").split(",") if s.strip()]
        merged = list(dict.fromkeys(existing + detected))
        consultant.primary_skills = ", ".join(merged)

    consultant.base_resume_file_path = file_path
    consultant.base_resume_text = extracted_text
    # A new file replaces the old one's content entirely — clear the
    # structured JSON (base_resume_content) so the Edit Base Resume page's
    # GET /api/resume/base/content backfill re-parses THIS text instead of
    # silently continuing to show whatever was parsed from the previous
    # upload.
    consultant.base_resume_content = None
    await db.commit()
    _trigger_consultant_rematch(consultant.id)  # detected skills were added

    if old_file_path and old_file_path != file_path:
        try:
            await asyncio.to_thread(_delete_file_if_exists, old_file_path)
        except Exception as exc:
            logger.warning("Old resume not removed consultant_id=%s file=%s: %s", consultant.id, old_file_path, exc)

    await db.refresh(consultant)

    logger.info("Resume uploaded consultant_id=%s file=%s skills_detected=%d", consultant.id, file_path, len(detected))

    return ResumeUploadResponse(
        resume={
            "filename": file.filename or Path(file_path).name,
            "uploadedAt": datetime.utcnow().isoformat(),
            "sizeBytes": len(file_bytes),
        }
    )


@router.get(
    "/api/consultant/resume",
    summary="Get own resume metadata",
)
async def get_own_resume(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    if not consultant.base_resume_file_path:
        raise HTTPException(404, "No resume uploaded")

    from s3_service import get_s3_file_metadata
    # PERF FIX: same blocking-boto3-call issue as _consultant_to_profile_
    # response — thread-offload so this doesn't stall the event loop for
    # every other concurrent request while it waits on Spaces.
    size_bytes, _content_type = await asyncio.to_thread(get_s3_file_metadata, consultant.base_resume_file_path)

    return {
        "filename": Path(consultant.base_resume_file_path).name,
        "uploadedAt": consultant.updated_at.isoformat() if consultant.updated_at else None,
        "hasExtractedText": bool(consultant.base_resume_text),
        "extractedTextLength": len(consultant.base_resume_text or ""),
        "sizeBytes": size_bytes or 0,
    }


@router.delete(
    "/api/admin/consultants/{consultant_id}/resume",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete consultant resume (admin only)",
)
async def admin_delete_resume(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    consultant = await _get_consultant_or_404(db, consultant_id)

    if consultant.base_resume_file_path:
        await asyncio.to_thread(_delete_file_if_exists, consultant.base_resume_file_path)

    consultant.base_resume_file_path = None
    consultant.base_resume_text = None
    consultant.base_resume_content = None
    await db.commit()
    _trigger_consultant_rematch(consultant.id)


@router.get(
    "/api/consultant/experience",
    response_model=List[ExperienceResponse],
    summary="List own experience entries, current/most recent first",
)
async def list_own_experience(
    user_id: Optional[int] = Query(None, description="Admin/recruiter only — list a specific consultant's experience"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    consultant = await _resolve_experience_consultant(db, current_user, user_id)

    result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    # Always chronological (current/most recent first), including rows saved
    # before automatic ordering existed. sortOrder in the response is the
    # chronological position, since the frontend sorts by it client-side.
    responses = []
    for idx, e in enumerate(sort_experiences_chronologically(result.scalars().all())):
        resp = _exp_to_response(e)
        resp.sortOrder = idx
        responses.append(resp)
    return responses


@router.post(
    "/api/consultant/experience",
    response_model=ExperienceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add an experience entry",
)
async def create_experience(
    payload: ExperienceRequest,
    background_tasks: BackgroundTasks,
    user_id: Optional[int] = Query(None, description="Admin/recruiter only — add on a specific consultant's behalf"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    consultant = await _resolve_experience_consultant(db, current_user, user_id)

    # Position is decided by dates, not by insertion: the new row is placed
    # by renumber_experiences_chronologically() right after it's flushed
    # below (current/most recent first — see experience_order.py).
    exp = ConsultantExperience(
        consultant_id=consultant.id,
        client_name=payload.clientName,
        implementation_partner=payload.implementationPartner,
        project_title=(payload.projectTitle or "").strip() or None,
        role_title=payload.roleTitle,
        start_date=date(payload.startDate.year, payload.startDate.month, 1),
        end_date=date(payload.endDate.year, payload.endDate.month, 1) if payload.endDate else None,
        is_present=payload.isPresent,
        location=payload.location,
        work_mode=payload.workMode,
        work_mode_detail=payload.workModeDetail,
        technologies=payload.technologies,
        responsibilities=payload.responsibilities,
        achievements=payload.achievements,
        sort_order=0,
    )
    db.add(exp)
    await db.flush()
    await renumber_experiences_chronologically(db, consultant.id)

    # BUG FIX ("experience saved but popup still shows Add experience"):
    # commit the row FIRST and build the response, then run the base-resume /
    # resume_info sync. Before, a slow or failing sync made the request time
    # out or 500 AFTER the row was effectively saved, so the popup never
    # closed and the new role only appeared after a page refresh.
    await db.commit()
    await db.refresh(exp)
    response = _exp_to_response(exp)
    await _sync_experience_side_effects(db, consultant, background_tasks)
    return response


@router.put(
    "/api/consultant/experience/{experience_id}",
    response_model=ExperienceResponse,
    summary="Full update of an experience entry",
)
async def update_experience(
    experience_id: int,
    payload: ExperienceRequest,
    background_tasks: BackgroundTasks,
    user_id: Optional[int] = Query(None, description="Admin/recruiter only — edit on a specific consultant's behalf"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    consultant = await _resolve_experience_consultant(db, current_user, user_id)

    result = await db.execute(
        select(ConsultantExperience).where(
            ConsultantExperience.id == experience_id,
            ConsultantExperience.consultant_id == consultant.id,
        )
    )
    exp = result.scalars().first()
    if not exp:
        raise HTTPException(404, "Experience entry not found")

    exp.client_name = payload.clientName
    exp.implementation_partner = payload.implementationPartner
    # Only touch the project when the client actually sent it, so older
    # clients that don't know the field can't wipe it.
    if "projectTitle" in payload.model_fields_set:
        exp.project_title = (payload.projectTitle or "").strip() or None
    exp.role_title = payload.roleTitle
    exp.start_date = date(payload.startDate.year, payload.startDate.month, 1)
    # BUG FIX ("edit 2025–Present to 2016–2017 saves as 2016 – —"):
    # is_present MUST be assigned before end_date. models.py's
    # @validates("end_date") discards the end date whenever the row is
    # still marked is_present at the moment end_date is set — so assigning
    # end_date first (while the row still held its OLD is_present=True)
    # silently dropped the new end date, leaving end_date NULL with
    # is_present False. Setting is_present first lets the validator see
    # the new value.
    exp.is_present = payload.isPresent
    exp.end_date = date(payload.endDate.year, payload.endDate.month, 1) if payload.endDate else None
    exp.location = payload.location
    exp.work_mode = payload.workMode
    exp.work_mode_detail = payload.workModeDetail
    exp.technologies = payload.technologies
    exp.responsibilities = payload.responsibilities
    exp.achievements = payload.achievements
    # sort_order is no longer client-controlled (drag-to-reorder removed):
    # re-derive every row's position from dates, since an edited date can
    # move this entry.
    await renumber_experiences_chronologically(db, consultant.id)

    # Same fix as create_experience: save first, sync after.
    await db.commit()
    await db.refresh(exp)
    response = _exp_to_response(exp)
    await _sync_experience_side_effects(db, consultant, background_tasks)
    return response


@router.delete(
    "/api/consultant/experience/{experience_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an experience entry",
)
async def delete_experience(
    experience_id: int,
    background_tasks: BackgroundTasks,
    user_id: Optional[int] = Query(None, description="Admin/recruiter only — delete on a specific consultant's behalf"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    consultant = await _resolve_experience_consultant(db, current_user, user_id)

    result = await db.execute(
        select(ConsultantExperience).where(
            ConsultantExperience.id == experience_id,
            ConsultantExperience.consultant_id == consultant.id,
        )
    )
    exp = result.scalars().first()
    if not exp:
        raise HTTPException(404, "Experience entry not found")

    # BUG FIX ("delete returns 204 but the row is still there"): this
    # was indented one level too deep, inside the if not exp: raise
    # block above — since raise exits immediately, and that branch only
    # runs when exp is None, this line was completely unreachable dead
    # code. The endpoint ran to completion, committed successfully, and
    # returned 204 every time — without ever actually deleting anything.
    await db.delete(exp)
    await db.flush()
    await renumber_experiences_chronologically(db, consultant.id)

    # PERF: commit the delete first; resume rebuild + re-match run in the background.
    await db.commit()
    await _sync_experience_side_effects(db, consultant, background_tasks)


@router.patch(
    "/api/consultant/experience/reorder",
    summary="Legacy: drag-to-reorder was removed — re-applies chronological order",
)
async def reorder_experience(
    payload: ReorderRequest,
    background_tasks: BackgroundTasks,
    user_id: Optional[int] = Query(None, description="Admin/recruiter only — reorder on a specific consultant's behalf"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Kept only so an older cached frontend calling it doesn't error.
    Manual drag-to-reorder was removed: experience is always ordered by
    date (current/most recent first — see experience_order.py), so the
    submitted orderedIds are ignored and the chronological order is
    re-applied instead.
    """
    consultant = await _resolve_experience_consultant(db, current_user, user_id)

    await renumber_experiences_chronologically(db, consultant.id)

    from resume_router import sync_base_resume_text
    await sync_base_resume_text(db, consultant, None, background_tasks)
    await _sync_experience_into_resume_info(db, consultant)

    await db.commit()
    return {"message": f"Reordered {len(payload.orderedIds)} entries"}


@router.get(
    "/api/recruiter/consultants",
    summary="Get consultants assigned to the current recruiter — returns ConsultantDTO[]",
)
async def get_my_consultants(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns ConsultantDTO shape matching frontend recruiter.types.ts:
    { id, name, email, title }
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    result = await db.execute(
        select(Consultant)
        .join(RecruiterConsultant, RecruiterConsultant.consultant_id == Consultant.id)
        .where(
            RecruiterConsultant.recruiter_id == current_user.id,
            RecruiterConsultant.is_active == True,
        )
        .order_by(Consultant.full_name.asc())
    )
    consultants = result.scalars().all()
    return [
        {
            "id": str(c.id),
            "name": c.full_name or "",
            "email": c.email or "",
            "title": c.preferred_roles.split(",")[0].strip() if c.preferred_roles else "",
        }
        for c in consultants
    ]


@router.post(
    "/api/recruiter/consultants",
    status_code=status.HTTP_201_CREATED,
    summary="Assign a consultant to the current recruiter",
)
async def assign_consultant(
    payload: AssignConsultantRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "RECRUITER", "ADMIN")

    await _get_consultant_or_404(db, payload.consultantId)

    existing_q = await db.execute(
        select(RecruiterConsultant).where(
            RecruiterConsultant.recruiter_id == current_user.id,
            RecruiterConsultant.consultant_id == payload.consultantId,
        )
    )
    existing = existing_q.scalars().first()

    # The recruiter assigned this themselves: no "assigned" notice, but clear
    # a stale "was removed" notice for the same consultant.
    from notification_helper import notify_consultant_assigned

    if existing:
        if existing.is_active:
            raise HTTPException(409, "Consultant already assigned to this recruiter")
        existing.is_active = True
        await notify_consultant_assigned(db, current_user.id, payload.consultantId, notice=False)
        await db.commit()
        await db.refresh(existing)
        return {"id": str(existing.id), "message": "Assignment reactivated"}

    mapping = RecruiterConsultant(
        recruiter_id=current_user.id,
        consultant_id=payload.consultantId,
        is_active=True,
    )
    db.add(mapping)
    await db.flush()
    await notify_consultant_assigned(db, current_user.id, payload.consultantId, notice=False)
    await db.commit()
    await db.refresh(mapping)

    logger.info("Recruiter %s assigned consultant_id=%s", current_user.email, payload.consultantId)
    return {"id": str(mapping.id), "message": "Consultant assigned"}


@router.delete(
    "/api/recruiter/consultants/{consultant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Unassign a consultant from the current recruiter",
)
async def unassign_consultant(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "RECRUITER", "ADMIN")
    await _assert_recruiter_mapped(db, current_user.id, consultant_id)

    await db.execute(
        update(RecruiterConsultant)
        .where(
            RecruiterConsultant.recruiter_id == current_user.id,
            RecruiterConsultant.consultant_id == consultant_id,
        )
        .values(is_active=False)
    )
    # Their own action: drop their unread alerts for this consultant, no notice.
    from notification_helper import retract_for_removed_consultant
    await retract_for_removed_consultant(db, current_user.id, consultant_id, notice=False)
    await db.commit()
    logger.info("Recruiter %s unassigned consultant_id=%s", current_user.email, consultant_id)


@router.get(
    "/api/admin/consultants/{consultant_id}/recruiters",
    summary="List recruiters assigned to a consultant (admin only)",
)
async def list_recruiters_for_consultant(
    consultant_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    await _get_consultant_or_404(db, consultant_id)

    result = await db.execute(
        select(RecruiterConsultant, User)
        .join(User, User.id == RecruiterConsultant.recruiter_id)
        .where(RecruiterConsultant.consultant_id == consultant_id)
        .order_by(RecruiterConsultant.is_active.desc(), User.full_name.asc())
    )
    return [
        {
            "mappingId": str(m.id),
            "recruiterId": str(m.recruiter_id),
            "recruiterName": u.full_name,
            "recruiterEmail": u.email,
            "isActive": m.is_active,
            "assignedAt": m.created_at.isoformat() if m.created_at else None,
        }
        for m, u in result.all()
    ]


@router.put(
    "/api/admin/consultants/{consultant_id}/recruiters",
    summary="Replace recruiter assignments for a consultant (admin only)",
)
async def set_recruiters_for_consultant(
    consultant_id: int,
    recruiter_ids: List[int],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "ADMIN")
    consultant = await _get_consultant_or_404(db, consultant_id)

    recruiter_ids = list(dict.fromkeys(recruiter_ids))
    if recruiter_ids:
        found_rids = set(
            (await db.execute(
                select(User.id).where(
                    User.id.in_(recruiter_ids),
                    User.role == "RECRUITER",
                    User.is_authorized == True,
                )
            )).scalars().all()
        )
        for rid in recruiter_ids:
            if rid not in found_rids:
                raise HTTPException(404, f"Active recruiter with id={rid} not found")

    # Fetch all existing RecruiterConsultant rows for this consultant in one query
    existing_rows = (
        await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.consultant_id == consultant_id
            )
        )
    ).scalars().all()
    existing_by_rid = {rc.recruiter_id: rc for rc in existing_rows}

    # Who was active before — so only real changes notify anyone.
    prev_active = {rc.recruiter_id for rc in existing_rows if rc.is_active}

    # Deactivate all current
    for rc in existing_rows:
        rc.is_active = False

    # Activate or create specified ones
    for rid in recruiter_ids:
        existing = existing_by_rid.get(rid)
        if existing:
            existing.is_active = True
        else:
            db.add(RecruiterConsultant(
                recruiter_id=rid,
                consultant_id=consultant_id,
                is_active=True,
            ))
    await db.flush()

    # Notifications: newly assigned recruiters hear about it (and lose any
    # stale "removed" notice); dropped recruiters get the removal cleanup.
    from notification_helper import notify_consultant_assigned, retract_for_removed_consultant
    new_set = set(recruiter_ids)
    for rid in sorted(new_set - prev_active):
        await notify_consultant_assigned(db, rid, consultant_id)
    for rid in sorted(prev_active - new_set):
        await retract_for_removed_consultant(db, rid, consultant_id)

    await db.commit()

    # Return the fresh assignment list along with the message so the
    # frontend can update immediately instead of waiting on a refetch
    # (and doesn't need to guess at names from raw ids).
    result = await db.execute(
        select(RecruiterConsultant, User)
        .join(User, User.id == RecruiterConsultant.recruiter_id)
        .where(
            RecruiterConsultant.consultant_id == consultant_id,
            RecruiterConsultant.is_active == True,
        )
        .order_by(User.full_name.asc())
    )
    assigned_recruiters = [
        {"id": str(u.id), "name": u.full_name, "email": u.email} for _, u in result.all()
    ]

    consultant_label = consultant.full_name or consultant.email or f"consultant {consultant_id}"
    return {
        "message": f"Updated recruiter assignments for {consultant_label}.",
        "assigned_recruiters": assigned_recruiters,
    }


@router.patch("/api/consultants/{consultant_id}/resume-rich-text", response_model=ProfileResponse)
async def update_consultant_resume_rich_text(
    consultant_id: int,
    payload: UpdateResumeRichTextPayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_role(current_user, "RECRUITER", "ADMIN")
    if current_user.role == "RECRUITER":
        await _assert_recruiter_mapped(db, current_user.id, consultant_id)

    consultant = await _get_consultant_or_404(db, consultant_id)

    consultant.resume_rich_text = payload.resumeRichText
    await db.commit()
    await db.refresh(consultant)

    count_result = await db.execute(
        select(func.count()).where(ConsultantExperience.consultant_id == consultant_id)
    )
    exp_count = count_result.scalar_one()
    return await _consultant_to_profile_response(db, consultant, exp_count, include_resume_size=False)