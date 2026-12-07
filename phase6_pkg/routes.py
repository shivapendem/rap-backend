from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession

from auth import get_current_user
from database import get_db
from claude_service import generate_tailored_resume
from resume_validation import get_missing_resume_fields, missing_fields_message
from experience_order import sort_experiences_chronologically
from models import (
    Consultant,
    ConsultantExperience,
    GeneratedResume,
    Requirement,
    RequirementConsultantMatch,
    RecruiterConsultant,
    User,
)

logger = logging.getLogger("phase6")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
ATS_PASS_THRESHOLD = 80
MAX_GENERATION_ATTEMPTS = 3
RESUME_UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads/resumes"))
BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
from .skill_scoring import _build_resume_filename, _ats_score
from .docx_generator import _generate_docx_to_s3
from .ai_tailoring import (
    _build_profile_resume_info, _build_download_urls,
    _build_resume_data_dto, _build_generate_result_dto, _run_generation_pipeline,
)

router = APIRouter()

def _require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires role: {list(roles)}",
        )


async def _get_consultant_for_user(db: AsyncSession, user: User) -> Consultant:
    result = await db.execute(select(Consultant).where(Consultant.user_id == user.id))
    consultant = result.scalars().first()
    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found for this user")
    return consultant


async def _get_requirement_or_404(db: AsyncSession, requirement_id: int) -> Requirement:
    result = await db.execute(select(Requirement).where(Requirement.id == requirement_id))
    req = result.scalars().first()
    if not req:
        raise HTTPException(status_code=404, detail="Requirement not found")
    return req


async def _get_match_or_404(
    db: AsyncSession, requirement_id: int, consultant_id: int
) -> RequirementConsultantMatch:
    result = await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.requirement_id == requirement_id,
            RequirementConsultantMatch.consultant_id == consultant_id,
        )
    )
    match = result.scalars().first()
    if not match:
        raise HTTPException(
            status_code=404,
            detail="No match found. Consultant must be matched to this requirement first (Phase 4).",
        )
    return match


@router.post(
    "/api/consultant/requirements/{requirement_id}/generate-resume",
    summary="Generate AI-tailored resume (Task 1) — returns GenerateResumeResultDTO",
)
async def generate_resume(
    requirement_id: int,
    template: str = "classic",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    CONSULTANT role only — per doc code example: require_role('CONSULTANT').
    Returns GenerateResumeResultDTO matching frontend types/index.ts.

    BUG FIX ("tailored resume — missing experience style, consider all
    templates"): `template` used to not exist as a parameter anywhere in
    this endpoint at all — every generation was hardcoded to "classic" no
    matter what. Query param (not a request body) so existing callers
    that POST with no body at all keep working unchanged.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)
    match = await _get_match_or_404(db, requirement_id, consultant.id)

    # Check max attempts — frontend MAX_ATTEMPTS = 3
    existing_count_result = await db.execute(
        select(func.count()).select_from(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
        )
    )
    existing_count = existing_count_result.scalar_one() or 0
    if existing_count >= MAX_GENERATION_ATTEMPTS:
        raise HTTPException(
            status_code=422,
            detail=f"Maximum {MAX_GENERATION_ATTEMPTS} generation attempts reached for this requirement.",
        )

    # Validate prerequisites
    # BUG FIX: this only checked base_resume_text/primary_skills — it never
    # looked at experience or education at all, so a consultant with a
    # skills list but no experience/education entries sailed through this
    # check and got an AI call that produced a mostly-empty resume. Build
    # the same resume_info the AI call itself will use and check all three
    # required sections (skills, experience, education) up front.
    exp_result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    experiences_for_check = exp_result.scalars().all()
    profile_resume_info = _build_profile_resume_info(
        consultant, experiences_for_check, current_user.resume_info or {}
    )
    missing_fields = get_missing_resume_fields(profile_resume_info)
    if missing_fields:
        raise HTTPException(
            status_code=422,
            detail={
                "message": missing_fields_message(missing_fields),
                "missing_fields": missing_fields,
            },
        )
    if not requirement.job_description:
        raise HTTPException(
            status_code=422,
            detail="This requirement has no job description. Cannot generate a tailored resume.",
        )

    generated = await _run_generation_pipeline(
        db=db,
        consultant=consultant,
        requirement=requirement,
        match=match,
        current_user=current_user,
        attempt=existing_count + 1,
        template=template,
    )

    try:
        from phase5 import _broadcast_event
        await _broadcast_event("resume_generated", {
            "resume_id": str(generated.id),
            "consultant_id": str(consultant.id),
            "requirement_id": str(requirement_id),
            "status": generated.generation_status,
            "ats_score": float(generated.ats_score) if generated.ats_score is not None else None,
        })
    except ImportError:
        pass

    return _build_generate_result_dto(generated, requirement_id)


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume",
    summary="Get current resume data — returns ResumeDataDTO (fresh download URLs every call)",
)
async def get_resume(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns ResumeDataDTO exactly matching frontend types/index.ts.
    staleTime: 0 in frontend — fresh download URLs on every call per spec.
    Returns null-equivalent (404) if no resume exists → frontend redirects to dashboard.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    return _build_resume_data_dto(generated, requirement)


class GeneratedResumeContentDTO(BaseModel):
    resumeContent: dict
    requirementRole: str
    clientName: str
    # BUG FIX ("tailored resume — after finalize, view/download missing
    # experience style"): this DTO never included template at all, so
    # GeneratedResumeEditorPage.tsx's `resume?.template` was always
    # undefined and silently fell back to "classic" in its own preview —
    # completely independent of whatever the actual saved resume used,
    # even after every other piece of this fix. Last missing link.
    template: str = "classic"


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume/content",
    response_model=GeneratedResumeContentDTO,
    summary="Get the editable structured content behind a tailored resume",
)
async def get_resume_content(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    NEW: powers the dashboard's Edit action for tailored resumes. Nothing
    previously exposed resume_content — only the PDF/DOCX and ATS
    breakdown, via get_resume above. Same authorization lookup as that
    endpoint, just returning the structured JSON instead of file links.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    return GeneratedResumeContentDTO(
        resumeContent=generated.resume_content or {},
        requirementRole=requirement.role,
        clientName=requirement.client or "",
        template=generated.template or "classic",
    )


class UpdateGeneratedResumeRequest(BaseModel):
    resumeContent: dict
    # BUG FIX ("tailored resume — missing experience style, consider all
    # templates"): same gap as generate_resume — no way to ever set or
    # change a template for this resume. Optional so existing callers
    # that only send resumeContent keep the resume's current template
    # unchanged rather than silently resetting it.
    template: Optional[str] = None


@router.put(
    "/api/consultant/requirements/{requirement_id}/resume/content",
    summary="Save edits to a tailored resume and regenerate its PDF/DOCX",
)
async def update_resume_content(
    requirement_id: int,
    request: UpdateGeneratedResumeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    NEW: the dashboard previously had no way to edit a tailored resume at
    all — this saves the edited content AND regenerates the actual
    downloadable files, so the PDF/DOCX a consultant downloads always
    matches what they last edited. Re-scores ATS against the same
    requirement/match so the score stays meaningful after edits, using
    the same pipeline as initial generation (_generate_docx,
    _convert_to_pdf, upload_file_to_s3).
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    resume_data = request.resumeContent
    if not isinstance(resume_data, dict) or not any(
        resume_data.get(k) for k in ("summary", "skills", "experience", "education", "raw_text")
    ):
        raise HTTPException(
            status_code=422,
            detail="resumeContent must be a non-empty object with resume sections.",
        )

    if request.template is not None:
        allowed_templates = {"classic", "compact", "modern", "executive", "timeline"}
        if request.template not in allowed_templates:
            raise HTTPException(
                status_code=422,
                detail=f"template must be one of: {sorted(allowed_templates)}",
            )

    generated.resume_content = resume_data

    # Re-score against the same requirement/match this resume was
    # originally tailored for, so editing doesn't silently zero the score.
    match_result = await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.consultant_id == consultant.id,
            RequirementConsultantMatch.requirement_id == requirement_id,
        )
    )
    match = match_result.scalars().first()
    matched_skills = (match.matched_skills if match else None) or []
    missing_skills = (match.missing_skills if match else None) or []
    jd_skills = matched_skills + missing_skills

    resume_text_parts = [
        resume_data.get("summary", ""),
        " ".join(resume_data.get("skills", [])),
        requirement.role,
    ]
    for exp in resume_data.get("experience", []):
        resume_text_parts.append(exp.get("role", ""))
        resume_text_parts.append(" ".join(exp.get("bullets", [])))
    resume_text = " ".join(resume_text_parts)

    if jd_skills:
        ats_total, kw_score, role_score, fmt_score, ats_matched, ats_missing = _ats_score(
            jd_skills, resume_text, requirement.role
        )
        generated.ats_score = ats_total
        generated.ats_keyword_score = kw_score
        generated.ats_role_score = role_score
        generated.ats_format_score = fmt_score
        generated.ats_matched_keywords = ats_matched
        generated.ats_missing_keywords = ats_missing

    # Rebuild the actual files from the edited content — same file layout
    # and naming as initial generation, so download links keep working.
    full_name = (consultant.full_name or "").strip()
    name_parts = full_name.split() if full_name else ["", ""]
    first_name = name_parts[0] if name_parts else ""
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

    base_filename_with_ext = _build_resume_filename(
        first_name=first_name,
        last_name=last_name,
        role=requirement.role,
        client_name=requirement.client,
        vendor_name=requirement.vendor,
        years_exp=consultant.total_experience_years,
    )
    base_stem = base_filename_with_ext.removesuffix(".pdf")

    # BUG FIX ("tailored resume — missing experience style"): update the
    # stored template if the caller sent one, then always regenerate
    # using generated.template (never the hardcoded classic default) —
    # same read-after-write pattern the admin Resume model already uses.
    if request.template is not None:
        generated.template = request.template

    # Release read transaction before S3 upload.
    await db.commit()

    try:
        docx_path = await _generate_docx_to_s3(
            resume_data, generated.template or "classic", consultant.id, requirement.id, base_stem
        )
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to regenerate DOCX: {exc}")

    generated.filename = base_filename_with_ext
    generated.docx_path = str(docx_path)
    generated.pdf_path = None
    final_status = "READY" if (generated.ats_score or 0) >= 80 else "NEEDS_IMPROVEMENT"
    generated.status = final_status
    generated.generation_status = "COMPLETED" if final_status == "READY" else final_status

    if match is not None:
        match.resume_status = "READY_TO_APPLY" if final_status == "READY" else "RESUME_GENERATED"

    await db.commit()
    await db.refresh(generated)

    return _build_resume_data_dto(generated, requirement)


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume/history",
    summary="Get all generation attempts — returns ResumeHistoryDTO",
)
async def get_resume_history(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns ResumeHistoryDTO matching frontend types/index.ts:
    { requirementId, attempts: [{ attemptNumber, atsScore, generatedAt }] }
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    result = await db.execute(
        select(GeneratedResume)
        .where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
        )
        .order_by(GeneratedResume.created_at.asc())
    )
    resumes = result.scalars().all()

    attempts = [
        {
            "attemptNumber": r.generation_attempt,
            "atsScore": float(r.ats_score or 0),
            "generatedAt": r.created_at.isoformat() if r.created_at else "",
        }
        for r in resumes
    ]

    return {
        "requirementId": str(requirement_id),
        "attempts": attempts,
    }


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume/download/{file_type}",
    summary="Download resume file (pdf or docx) — serves actual file",
    response_class=FileResponse,
)
async def download_resume(
    requirement_id: int,
    file_type: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Serves the actual DOCX file.
    Frontend DownloadButtonGroup and ResumeActionCell both link to this URL.
    file_type must be 'docx' — PDF generation was removed (DOCX-only now,
    for consistency with the admin Resume model's file handling, which
    dropped its own LibreOffice PDF-conversion step for the same reason:
    it didn't reliably preserve template formatting).
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    if file_type == "pdf":
        raise HTTPException(
            status_code=410,
            detail="PDF downloads have been removed — resumes are now DOCX-only. Use file_type=docx.",
        )
    if file_type != "docx":
        raise HTTPException(status_code=422, detail="file_type must be 'docx'")

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    file_path = generated.docx_path

    # generated.filename is always stored ending in ".pdf" (see
    # _build_resume_filename — it hardcodes the suffix, a leftover from
    # when PDF was the primary format); force the extension to .docx
    # regardless of what's stored, since that's the only format served now.
    stored_name = generated.filename or Path(file_path).name
    stem = stored_name.rsplit(".", 1)[0] if "." in stored_name else stored_name
    correct_filename = f"{stem}.docx"

    if file_path and not Path(file_path).exists():
        await db.commit()
        from s3_service import download_file_from_s3
        body, content_type = await asyncio.to_thread(download_file_from_s3, file_path)
        if body:
            from fastapi.responses import Response
            return Response(
                content=body,
                media_type=content_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={
                    "Content-Disposition":
                        f'attachment; filename="{correct_filename}"'
                },
            )

    if not file_path or not Path(file_path).exists():
        raise HTTPException(
            status_code=404,
            detail="DOCX file not available.",
        )

    return FileResponse(
        path=file_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=correct_filename,
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/api/recruiter/consultants/{consultant_id}/requirements/{requirement_id}/resume",
    summary="Get resume data for a consultant (recruiter/admin view) — returns ResumeDataDTO",
)
async def get_resume_recruiter_view(
    consultant_id: int,
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Recruiter/Admin view. Enforces recruiter→consultant mapping for RECRUITER role.
    Returns same ResumeDataDTO shape as the consultant endpoint.
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    if current_user.role == "RECRUITER":
        mapping_result = await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )
        if not mapping_result.scalars().first():
            raise HTTPException(status_code=403, detail="Consultant not assigned to this recruiter")

    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant_id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    return _build_resume_data_dto(generated, requirement)
