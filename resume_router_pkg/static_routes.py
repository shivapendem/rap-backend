import os
import io
import json
import re
import uuid
import math
import asyncio
from collections import OrderedDict as _OrderedDict
from typing import Optional, List
from pathlib import Path
from datetime import datetime, timezone, date, timedelta
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
from fastapi.responses import Response
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import true, func, or_, and_
from sqlalchemy.orm import load_only

from database import get_db
from models import User, Resume, ConsultantExperience, Consultant, RecruiterConsultant
from experience_order import renumber_experiences_chronologically, sort_experiences_chronologically
from auth import get_current_user
from s3_service import upload_file_to_s3, generate_presigned_url, delete_file_from_s3, download_file_from_s3, get_s3_file_metadata
from claude_service import generate_tailored_resume, categorize_skills_with_tier
from phase8_ai_usage_service import save_openai_rate_limits
from resume_validation import get_missing_resume_fields, missing_fields_message
from phase3 import _extract_text_from_docx, _trigger_consultant_rematch
from contact_format import format_us_phone, normalize_linkedin_url
from email_queue import is_service_account_email
from permission_service import RECRUITER_CAN_TARGET_ANY_CONSULTANT
from .schemas import *
from .helpers import *
from .text_parser import *

router = APIRouter()

@router.get("/completeness")
async def get_resume_completeness(
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Pre-check the frontend calls before letting someone hit "Generate Resume".
    Returns which of skills/experience/education are still missing so the UI
    can show a checklist and disable the button, instead of the person
    finding out only after burning an AI call on a useless resume.
    """
    target_user_id, target_user = await _resolve_target_user(user_id, current_user, db)
    resume_info = await _build_resume_info(target_user, db)
    missing_fields = get_missing_resume_fields(resume_info)

    # Surface the target consultant's status so the "Generate/Regenerate
    # Resume" page (shared across admin/recruiter/consultant) can show a
    # clear "this consultant is inactive" indicator instead of the admin/
    # recruiter only finding out something's off after generating anyway.
    consultant_res = await db.execute(
        select(Consultant.id, Consultant.status).where(Consultant.user_id == target_user_id)
    )
    consultant_row = consultant_res.first()
    consultant_id = consultant_row[0] if consultant_row else None
    consultant_status = consultant_row[1] if consultant_row else None

    return {
        "user_id": target_user_id,
        "consultant_id": consultant_id,
        "complete": len(missing_fields) == 0,
        "missing_fields": missing_fields,
        "message": missing_fields_message(missing_fields) if missing_fields else None,
        "consultant_status": consultant_status,
        "is_active": bool(target_user.is_authorized),
    }


@router.post("/generate-from-template", response_model=dict)
async def generate_resume_from_template(
    request: ResumeCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    import tempfile
    import traceback
    import logging
    
    logger = logging.getLogger(__name__)

    target_user_id, target_user = await _resolve_target_user(request.user_id, current_user, db)
    resume_info = await _build_resume_info(target_user, db, request.experience_ids)
    
    # Get the rich text template
    result = await db.execute(select(Consultant).where(Consultant.user_id == target_user_id))
    consultant = result.scalars().first()
    
    if not consultant or not consultant.resume_rich_text:
        raise HTTPException(
            status_code=400,
            detail="Consultant does not have a rich text resume template. Please create one in the editor first."
        )
        
    template_html = consultant.resume_rich_text

    missing_fields = get_missing_resume_fields(resume_info)
    if missing_fields:
        raise HTTPException(
            status_code=422,
            detail={
                "message": missing_fields_message(missing_fields),
                "missing_fields": missing_fields,
            },
        )

    await db.commit()  # BE-5: no open transaction while Claude is called
    try:
        from claude_service import generate_template_values
        generated_data, rate_limits, usage_info = await asyncio.to_thread(
            generate_template_values, resume_info, request.job_description or "General Role"
        )
        if rate_limits:
            await save_openai_rate_limits(db, rate_limits)
        if usage_info:
            from phase8_ai_usage_service import log_ai_usage
            await log_ai_usage(
                db,
                purpose="resume_generation_template",
                model="claude-sonnet-4-6",
                input_tokens=usage_info["input_tokens"],
                output_tokens=usage_info["output_tokens"],
                consultant_id=str(target_user_id),
            )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI Generation failed: {e}")

    # Parse template with generated_data (escape interpolated values to prevent HTML injection)
    from html import escape as _html_escape
    parsed_html = template_html

    parsed_html = parsed_html.replace("{resume_full_name}", _html_escape(target_user.full_name or "", quote=True))
    parsed_html = parsed_html.replace("{job_role}", _html_escape(generated_data.get("summary", "") or "", quote=True))
    parsed_html = parsed_html.replace("{skills}", _html_escape(", ".join(generated_data.get("skills", []) or []), quote=True))
    parsed_html = parsed_html.replace("{work_role}", _html_escape(consultant.preferred_roles or "", quote=True))

    parsed_html = parsed_html.replace("{phone}", _html_escape(target_user.mobile_number or consultant.phone or "", quote=True))
    parsed_html = parsed_html.replace("{email}", _html_escape(target_user.email or consultant.email or "", quote=True))
    parsed_html = parsed_html.replace("{linkedin}", _html_escape(target_user.linkedin_url or consultant.linkedin_url or "", quote=True))
    parsed_html = parsed_html.replace("{location}", _html_escape(consultant.current_location or "", quote=True))

    education = resume_info.get("education", []) or []
    ed_str = ", ".join([
        f"{_html_escape(str(e.get('degree', '')), quote=True)} from {_html_escape(str(e.get('institution', '')), quote=True)}"
        for e in education if e.get('degree') or e.get('institution')
    ])
    parsed_html = parsed_html.replace("{education}", ed_str)

    base_experiences = resume_info.get("experience", []) or []
    experiences = generated_data.get("experience", []) or []

    for i, exp in enumerate(experiences):
        n = i + 1
        short_id = None
        if i < len(base_experiences):
            base_exp_id = base_experiences[i].get("id", "")
            if base_exp_id:
                short_id = str(base_exp_id).split("-")[0]

        tags_to_replace = [str(n)]
        if short_id:
            tags_to_replace.append(short_id)

        role_html = _html_escape(exp.get("role", "") or "", quote=True)
        company_html = _html_escape(exp.get("employer", "") or exp.get("client", "") or "", quote=True)
        start_date = exp.get("start") or (base_experiences[i].get("start_date", "") if i < len(base_experiences) else "")
        end_date = exp.get("end") or (base_experiences[i].get("end_date", "Present") if i < len(base_experiences) else "Present")
        duration_str = _html_escape(f"{start_date} to {end_date}", quote=True)

        bullets = exp.get("bullets", []) or []
        bullets_html = "<ul>" + "".join([f"<li>{_html_escape(str(b), quote=True)}</li>" for b in bullets]) + "</ul>" if bullets else ""

        base_achievements = base_experiences[i].get("achievements", "") if i < len(base_experiences) else ""
        achievements_html = "<ul>" + "".join([f"<li>{_html_escape(b.strip(), quote=True)}</li>" for b in base_achievements.split('\n') if b.strip()]) + "</ul>" if base_achievements else ""

        for tag in tags_to_replace:
            parsed_html = parsed_html.replace(f"{{job_title_{tag}}}", role_html)
            parsed_html = parsed_html.replace(f"{{company_{tag}}}", company_html)
            parsed_html = parsed_html.replace(f"{{duration_{tag}}}", duration_str)
            parsed_html = parsed_html.replace(f"{{dates_{tag}}}", duration_str)
            parsed_html = parsed_html.replace(f"{{role_{tag}}}", bullets_html)
            parsed_html = parsed_html.replace(f"{{achievements_{tag}}}", achievements_html)

    # BUG FIX ("Edit Resume preview shows one template, View/Download show
    # a different one"): this used to build the final file by directly
    # LibreOffice-converting parsed_html (the consultant's raw rich-text
    # template) to PDF — a separate rendering path from every other
    # screen, AND a lossy one (LibreOffice doesn't reliably preserve
    # shading/border formatting on conversion). Edit Resume's preview and
    # the DOCX download both render `resume.data` through _generate_docx's
    # TEMPLATE_CONFIG layouts, keyed off resume.template — which this
    # endpoint never set either, silently defaulting to "classic". Route
    # through that exact same DOCX-only pipeline and persist template, so
    # Edit, View, and Download all read the one same file.
    s3_key = None
    # BUG FIX ("Edit shows exact template but View/Download show a
    # different style"): the comment above already explains the intent
    # (Edit/View/Download all read the same _generate_docx-rendered file,
    # keyed by resume.template) — but this line never actually read the
    # template the request carries (ResumeCreateRequest.template, set
    # from whatever style the consultant picked), it just hardcoded
    # "classic" unconditionally. Edit renders straight from what was just
    # picked in the UI, so it looked right; View/Download render from
    # this saved Resume row, which was always "classic" regardless.
    resume_template = request.template or "classic"
    if not request.draft:
        try:
            from phase6 import _generate_docx

            # BUG FIX ("education/linkedin/etc. missing while generating
            # tailored resume"): generate_template_values() only ever
            # returns summary/skills/experience/ats_score (see its
            # docstring — "ONLY the core fields needed for templating"),
            # but _generate_docx builds a FULL resume document and needs
            # name/email/phone/location/linkedin/education/certifications
            # too. Those were never in generated_data at all, so every
            # DOCX built through this template flow silently rendered
            # without them regardless of how complete the consultant's
            # actual profile was. Merge the real profile fields in — same
            # field names/shape generate_tailored_resume's mock_fallback
            # already uses for the same _generate_docx call elsewhere —
            # without touching the AI-tailored summary/skills/experience.
            docx_data = {
                "name": resume_info.get("full_name", ""),
                "email": resume_info.get("email", ""),
                "phone": resume_info.get("phone", ""),
                "location": resume_info.get("location", ""),
                "linkedin": resume_info.get("linkedin", ""),
                "github": resume_info.get("github", ""),
                "education": resume_info.get("education") or resume_info.get("educational_background") or [],
                "certifications": resume_info.get("certifications") or [],
                "technical_proficiencies": resume_info.get("technical_proficiencies"),
                **generated_data,
            }

            # BUG FIX ("experience style and format missing" — the accent-
            # box border/bold company line, timeline connector, and dates
            # all silently disappeared): generate_template_values() asks
            # the AI for experience entries shaped {"role", "employer",
            # "bullets"} only (see its own prompt schema) — no dates at
            # all, and "employer" instead of the "client"/"company" key
            # _generate_docx's EXPERIENCE section actually reads
            # (`exp.get("client") or exp.get("company")`). Every entry's
            # company name and dates came back blank, which also skipped
            # the styling attached to that header line, since it's only
            # drawn when company_text or date_str is non-empty. Normalize
            # field names and backfill start/end from the real profile
            # experience (resume_info["experience"], same order the AI
            # was given them in) rather than inventing dates.
            real_experience = resume_info.get("experience") or []
            normalized_experience = []
            for i, exp in enumerate(docx_data.get("experience") or []):
                real_exp = real_experience[i] if i < len(real_experience) else {}
                normalized_experience.append({
                    **exp,
                    "company": exp.get("company") or exp.get("client") or exp.get("employer") or real_exp.get("company", ""),
                    "start": exp.get("start") or real_exp.get("start", ""),
                    "end": exp.get("end") or real_exp.get("end", ""),
                })
            docx_data["experience"] = normalized_experience

            with tempfile.TemporaryDirectory(prefix="resume_template_") as tmpdir:
                docx_path = Path(tmpdir) / "resume.docx"

                await asyncio.to_thread(_generate_docx, docx_data, docx_path, template=resume_template)

                s3_key = f"resumes/{target_user_id}/{uuid.uuid4()}.docx"
                await db.commit()
                with open(docx_path, "rb") as f:
                    # PERF FIX: blocking boto3 upload off the event loop —
                    # same class of fix as _regenerate_base_resume_docx_file.
                    success = await asyncio.to_thread(
                        upload_file_to_s3, f, s3_key,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                if not success:
                    logger.error("Failed to upload template DOCX to S3")
                    s3_key = None
        except Exception as e:
            logger.error(f"Failed to generate or upload DOCX: {e}")
            logger.error(traceback.format_exc())

    ats_score = math.floor(generated_data.get("ats_score", 0)) if generated_data.get("ats_score") else 85

    new_resume = Resume(
        user_id=target_user_id,
        title=request.title,
        job_description=request.job_description,
        # Was `generated_data` — the same sparse summary/skills/
        # experience/ats_score dict passed to _generate_docx before the
        # merge fix above. Saving that meant any later re-read of this
        # resume (re-edit, re-download) lost name/education/linkedin/etc.
        # all over again, even though the DOCX itself now has them.
        # `docx_data` is the merged, complete version — keep the two in
        # sync.
        data=docx_data if not request.draft else generated_data,
        template=resume_template,
        status='draft' if request.draft else ('completed' if s3_key else 'failed_upload'),
        s3_key=s3_key,
        ats_score=ats_score
    )
    db.add(new_resume)
    await db.commit()
    await db.refresh(new_resume)

    return {
        "id": new_resume.id,
        "title": new_resume.title,
        "is_draft": new_resume.status == "draft",
        "s3_url": generate_presigned_url(new_resume.s3_key) if new_resume.s3_key else None,
        "ats_score": new_resume.ats_score,
        "data": new_resume.data,
        "parsed_html": parsed_html
    }


@router.post("/generate", response_model=ResumeResponse)
async def generate_resume(
    request: ResumeCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    target_user_id, target_user = await _resolve_target_user(request.user_id, current_user, db)

    # ONE generated resume per consultant + requirement: a second Generate
    # gets 409 with the existing resume, so the screen can offer it instead.
    if request.requirement_id:
        existing = await _existing_generated_resume(db, target_user_id, request.requirement_id, expire_stale=True)
        if existing is not None:
            raise HTTPException(status_code=409, detail={
                "code": "already_generated",
                "message": "A resume has already been generated for this candidate and requirement.",
                "resume": _existing_generated_info(existing),
            })

    resume_info = await _build_resume_info(target_user, db, request.experience_ids)

    # Guard rail: don't waste an AI call generating a resume from a profile
    # that's missing skills/experience/education — that just produces a
    # resume nobody can use. Fail fast with exactly what's missing so the
    # frontend (or the caller) can tell the consultant what to go fill in.
    missing_fields = get_missing_resume_fields(resume_info)
    if missing_fields:
        raise HTTPException(
            status_code=422,
            detail={
                "message": missing_fields_message(missing_fields),
                "missing_fields": missing_fields,
            },
        )

    if request.ai:
        return await _queue_ai_resume(request, target_user_id, resume_info, db, current_user)

    try:
        jd_skills = request.jd_skills
        if not jd_skills and request.requirement_id:
            from models import Requirement
            req_row = (await db.execute(
                select(Requirement).where(Requirement.id == request.requirement_id)
            )).scalar_one_or_none()
            if req_row is not None and isinstance(req_row.parsed_fields, dict):
                jd_skills = req_row.parsed_fields.get("skills") or None
        # Also add the skills the ATS scorer below detects in the JD text, so
        # the generated resume covers everything the score checks (whole-word
        # matches only — see skill_augment.verify_detected_skills).
        from phase3 import _detect_skills as _p3_detect, _SKILL_ALIASES as _p3_aliases
        from skill_augment import verify_detected_skills
        jd_text_skills = verify_detected_skills(
            request.job_description or "", _p3_detect(request.job_description or ""), _p3_aliases
        )
        jd_skills = list(dict.fromkeys([*(jd_skills or []), *jd_text_skills]))
        await db.commit()
        generated_data, rate_limits, usage_info = await asyncio.to_thread(
            generate_tailored_resume,
            resume_info,
            request.job_description or "General Role",
            request.target_role,
            jd_skills,
        )
        if rate_limits:
            await save_openai_rate_limits(db, rate_limits)
        if usage_info:
            from phase8_ai_usage_service import log_ai_usage
            await log_ai_usage(
                db,
                purpose="resume_generation",
                model="claude-sonnet-4-6",
                input_tokens=usage_info["input_tokens"],
                output_tokens=usage_info["output_tokens"],
                consultant_id=str(target_user_id),
            )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI Generation failed: {e}")
    # Compute a real ATS score from the generated resume vs. the job description.
    # Reuses phase6's keyword scorer and phase3's skill detector. Left as None
    # (no badge shown) when the JD has no recognizable skills to match against.
    ats_value = None
    try:
        from phase6 import _ats_score
        from phase3 import _detect_skills, _SKILL_ALIASES as _p3_aliases
        from skill_augment import verify_detected_skills
        # Whole-word JD skills only: the raw detector also "found" Go in
        # "good", Machine Learning in "HTML" etc., which then counted as
        # missing and dragged the score down for skills the JD never asked for.
        jd_skills = list(dict.fromkeys(
            verify_detected_skills(request.job_description or "", _detect_skills(request.job_description or ""), _p3_aliases)
            + (generated_data.get("missing_skills") or [])
        ))
        if jd_skills:
            text_parts = [
                generated_data.get("summary", ""),
                " ".join(generated_data.get("skills", []) or []),
                request.target_role or "",
            ]
            for exp in generated_data.get("experience", []) or []:
                text_parts.append(exp.get("role", ""))
                text_parts.append(" ".join(exp.get("bullets", []) or []))
            resume_text = " ".join(text_parts)
            # A skill written under another of its names ("Google Cloud" for
            # GCP, "k8s" for Kubernetes) counts as present: append the
            # canonical names whose aliases appear as whole words.
            resume_text += " " + " ".join(
                verify_detected_skills(resume_text, list(_p3_aliases.keys()), _p3_aliases)
            )
            ats_total, *_ = _ats_score(jd_skills, resume_text, request.target_role or "")
            ats_value = int(round(ats_total))
    except Exception as e:
        print(f"ATS scoring failed, leaving score empty: {e}")
        from error_logger import log_db_error
        await log_db_error(stage="ats_scoring", error=e)
        ats_value = None
    # BUG FIX ("Skills Gap panel still shows after finalize"): same
    # reasoning as finalize_resume's fix below — only strip it when this
    # call is NOT a draft (i.e. it's the final saved version with no
    # separate /finalize call to catch it later). A draft keeps
    # missing_skills so the review screen can still act on it before the
    # resume is actually finalized.
    resume_data_to_save = dict(generated_data)
    resume_data_to_save["generated_by"] = _generated_by(current_user)
    if not request.draft:
        resume_data_to_save.pop("missing_skills", None)

    new_resume = Resume(
        user_id=target_user_id,
        requirement_id=request.requirement_id,
        title=request.title,
        target_role=request.target_role,
        job_description=request.job_description,
        data=resume_data_to_save,
        status='draft' if request.draft else 'generating',
        ats_score=ats_value,
        template=request.template or "classic",
    )

    db.add(new_resume)
    await db.commit()
    await db.refresh(new_resume)

    if request.draft:
        return new_resume

    # Generate DOCX using phase6 logic. No PDF step — see the matching
    # BUG FIX comment on finalize_resume: LibreOffice's PDF conversion
    # doesn't reliably preserve template formatting, so the DOCX itself
    # is now the one file every screen (Edit preview, View, Download)
    # reads from.
    from phase6 import _generate_docx

    resume_dir = Path("/tmp/resumes") / str(target_user_id) / str(new_resume.id)
    resume_dir.mkdir(parents=True, exist_ok=True)
    docx_path = resume_dir / "resume.docx"

    try:
        await asyncio.to_thread(_generate_docx, generated_data, docx_path, template=new_resume.template or "classic")
        docx_s3_key = f"users/{target_user_id}/resumes/{new_resume.id}/resume.docx"
        await db.commit()
        with open(docx_path, "rb") as f:
            # PERF FIX: blocking boto3 upload off the event loop.
            if await asyncio.to_thread(
                upload_file_to_s3,
                f, docx_s3_key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ):
                new_resume.s3_key = docx_s3_key
                new_resume.status = 'completed'
            else:
                new_resume.status = 'failed_upload'
    except Exception as e:
        new_resume.status = 'failed_generation'
        print(f"Resume generation failed: {e}")
        from error_logger import log_db_error
        await log_db_error(
            stage="resume_generate_docx",
            error=e,
            source_type="resume",
            source_id=str(new_resume.id),
        )
    finally:
        # S3-ONLY FIX: never leave the resume copy on the server disk
        import shutil as _shutil
        _shutil.rmtree(resume_dir, ignore_errors=True)

    await db.commit()
    await db.refresh(new_resume)

    return new_resume


@router.post("/upload", response_model=ResumeResponse)
async def upload_resume(
    title: str = Form(...),
    target_role: str = Form(None),
    # BUG FIX: this endpoint always saved the resume under the UPLOADER's
    # own account (current_user.id) — so when an admin/recruiter selected
    # a candidate on the My Resumes page and uploaded a PDF "for" them, it
    # actually got attached to the admin/recruiter's own account instead.
    # The upload itself succeeded (hence the success toast), but the
    # candidate's resume list is filtered by user_id, so it could never
    # show up there — looked exactly like "upload succeeds, nothing
    # appears". Now accepts an optional target_user_id so the frontend can
    # say who it's actually for.
    target_user_id: int = Form(None),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # CHANGE: was PDF-only ("Only PDF files are supported."). Now DOCX-only
    # instead — content-type and storage key updated to match.
    if not (file.filename or "").lower().endswith('.docx'):
        raise HTTPException(status_code=400, detail="Only .docx files are supported.")

    owner_id = current_user.id
    if target_user_id and target_user_id != current_user.id:
        if current_user.role not in ("ADMIN", "RECRUITER"):
            raise HTTPException(status_code=403, detail="Only admins/recruiters can upload a resume for someone else.")
        if current_user.role == "RECRUITER":
            allowed = await db.execute(
                select(Consultant.user_id).where(
                    Consultant.user_id == target_user_id,
                    _recruiter_target_scope(current_user.id),
                )
            )
            if not allowed.scalars().first():
                raise HTTPException(status_code=403, detail="That consultant isn't assigned to you.")
        owner_id = target_user_id

    # BUG FIX: nothing stopped uploading a resume with the exact same
    # title an owner already has — easy to do by accident (double-
    # clicking Upload, or re-uploading the same file after a page
    # refresh), and it silently clutters "My Resumes" with indistinguishable
    # duplicates. Scoped per owner_id (not per-uploader), so this applies
    # the same way whether a consultant uploads for themselves or an
    # admin/recruiter uploads on their behalf — and per role automatically,
    # since every role shares this one endpoint (PdfUploadModal.tsx).
    # Case-insensitive/trimmed so "My Resume" and "my resume " still count
    # as the same title. The synthetic base resume entry (id=-1, injected
    # in list_resumes rather than a real row here) is never a match target,
    # since this only ever queries real Resume rows.
    clean_title = title.strip()
    existing_title = await db.execute(
        select(Resume).where(
            Resume.user_id == owner_id,
            func.lower(Resume.title) == clean_title.lower(),
            Resume.deleted_at.is_(None),  # BE-7: a deleted title can be reused
        )
    )
    if existing_title.scalars().first():
        raise HTTPException(
            status_code=409,
            detail=f"A resume titled \"{clean_title}\" already exists. Please use a different title.",
        )

    s3_key = f"users/{owner_id}/resumes/{uuid.uuid4()}/final.docx"

    # Read into memory once (bounded) so the same bytes can both upload to Spaces
    # AND feed text extraction below — file.file's stream position isn't safe
    # to rely on after upload_fileobj() consumes it.
    max_resume_bytes = 10 * 1024 * 1024
    file_bytes = await file.read(max_resume_bytes + 1)
    if len(file_bytes) > max_resume_bytes:
        raise HTTPException(status_code=413, detail="Resume file must be 10 MB or smaller.")

    upload_error: list = []
    await db.commit()
    # PERF FIX: blocking boto3 upload off the event loop.
    success = await asyncio.to_thread(
        upload_file_to_s3,
        io.BytesIO(file_bytes),
        s3_key,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        _error_out=upload_error,
    )
    if not success:
        # BUG FIX ("Failed to upload file to S3" with no way to diagnose
        # without server logs): same real cause as the "Upload Failed"
        # status on generated resumes — this uses the exact same
        # "users/{owner_id}/resumes/..." key prefix, so whatever is
        # blocking writes there is hitting both endpoints identically.
        # Surface the real boto3/Spaces error in the response itself.
        detail = "Failed to upload file to S3."
        if upload_error:
            detail += f" (Storage error: {upload_error[0]})"
        raise HTTPException(status_code=500, detail=detail)

    # BUG FIX: manually-uploaded resumes previously had no extracted
    # content at all — `data` stayed the JSONB column's empty-dict default
    # forever. The "Edit" button in My Resumes always routed every non-base
    # resume to the structured JSON editor (personal info / experience /
    # education fields), which had nothing to populate those fields with,
    # so it silently rendered a blank template with just the label showing
    # — looked broken with no error anywhere. Extracting text here (same
    # DOCX -> text logic the base resume already uses) and storing it under
    # data["raw_text"] gives these resumes something real to edit, via a
    # plain-text editor instead of the structured one — see GET/PUT
    # /{id}/text below.
    extracted_text = await asyncio.to_thread(_extract_text_from_docx, file_bytes)
    if not (extracted_text or "").strip():
        # Text boxes / headers / content controls -- see
        # _deep_extract_text_from_docx. Only runs when the normal extractor
        # found nothing, so it can't change any resume that worked before.
        extracted_text = await asyncio.to_thread(_deep_extract_text_from_docx, file_bytes)

    new_resume = Resume(
        user_id=owner_id,
        title=title,
        target_role=target_role,
        s3_key=s3_key,
        status='completed',
        data={"raw_text": extracted_text},
    )

    db.add(new_resume)
    await db.commit()
    await db.refresh(new_resume)

    return new_resume


@router.get("/list", response_model=PaginatedResumes)
async def list_resumes(
    response: Response,
    page: int = 1,
    page_size: int = 10,
    search: Optional[str] = None,
    user_id: Optional[int] = None,
    requirement_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # BE-13: keep the page size within limits.
    page = max(1, page)
    page_size = max(1, min(page_size, 200))

    if current_user.role == "ADMIN":
        query = select(Resume)
    elif current_user.role == "RECRUITER":
        consultant_users_query = select(Consultant.user_id).where(
            _recruiter_consultant_scope(current_user.id)
        )
        query = select(Resume).where(
            or_(
                Resume.user_id == current_user.id,
                Resume.user_id.in_(consultant_users_query)
            )
        )
    else:
        query = select(Resume).where(Resume.user_id == current_user.id)

    if user_id:
        # Additional safety to only allow filtering if they have access
        if current_user.role == "ADMIN":
            query = query.where(Resume.user_id == user_id)
        elif current_user.role == "RECRUITER":
            if RECRUITER_CAN_TARGET_ANY_CONSULTANT:
                # explicit candidate picked on the Apply screen (any consultant)
                query = select(Resume).where(Resume.user_id == user_id)
            else:
                query = query.where(Resume.user_id == user_id)

    # BE-7: a deleted resume is only marked (deleted_at), so hide it here.
    # Applied after the user_id block above, which can rebuild the query.
    query = query.where(Resume.deleted_at.is_(None))

    if search:
        query = query.where(Resume.title.ilike(f"%{search}%"))

    # AI tailoring jobs (queued/running/failed) are not resumes yet.
    query = query.where(Resume.status.notin_(AI_JOB_STATUSES))
    query = query.order_by(Resume.created_at.desc())
    # JD-match mode (Apply screen): score every resume, so no paging.
    # PERF: no separate COUNT query (total = rows loaded) and the stored JD
    # text column is never loaded (it is dropped from this response anyway).
    if requirement_id:
        from sqlalchemy.orm import defer
        query = query.options(defer(Resume.job_description))
        # BE-13: one person's resumes are all scored (the one for this job
        # must not be cut off); only a list across everyone is capped.
        if user_id is None and current_user.role != "CONSULTANT":
            query = query.limit(500)
        resumes = (await db.execute(query)).scalars().all()
        total = len(resumes)
        page = 1
        page_size = max(total, 1)
    else:
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar_one()
        query = query.offset((page - 1) * page_size).limit(page_size)
        resumes = (await db.execute(query)).scalars().all()
    total_pages = math.ceil(total / page_size) if page_size > 0 else 0
    base_resume_text = ""

    # generate s3_url for each resume
    # PERF: the Apply screen (requirement_id) never uses s3_url — skip the
    # per-resume presign there.
    response_data = []
    for r in resumes:
        r_dict = {
            "id": r.id,
            "user_id": r.user_id,
            "requirement_id": r.requirement_id,
            "title": r.title,
            "target_role": r.target_role,
            "job_description": None if requirement_id else r.job_description,
            "data": r.data or {},
            "template": r.template or "classic",
            "s3_key": r.s3_key,
            "s3_url": generate_presigned_url(r.s3_key) if (r.s3_key and not requirement_id) else None,
            "ats_score": r.ats_score,
            "status": r.status,
            "download_count": r.download_count,
            "last_downloaded": r.last_downloaded,
            "created_at": r.created_at,
            "updated_at": r.updated_at
        }
        response_data.append(ResumeResponse(**r_dict))

    # --- Pin the consultant's base resume (from their profile) at the top ---
    # It lives on the consultants table + Spaces, not the resumes table, so we surface it
    # here as a read-only entry instead of duplicating a row (single source of truth).
    if page == 1:
        base_target_user_id = None
        if current_user.role == "CONSULTANT":
            base_target_user_id = current_user.id
        elif user_id:  # admin/recruiter viewing a specific candidate
            base_target_user_id = user_id

        if base_target_user_id is not None and (not search or search.lower() in "base resume"):
            base_consultant = (await db.execute(
                select(Consultant).where(Consultant.user_id == base_target_user_id)
            )).scalars().first()

            # FEATURE CHANGE: base resume is now generated from the
            # profile (see sync_base_resume_text in this file, called by
            # phase3.py on every profile/experience save) rather than
            # uploaded — base_resume_file_path is a legacy field from the
            # old upload flow and stays NULL forever for every consultant
            # going forward, so gating on it alone hid this card for
            # everyone. Show it whenever the consultant profile exists at
            # all; an empty/just-started profile still has a valid (if
            # sparse) generated resume to view/edit.
            if base_consultant:
                base_resume_text = base_consultant.base_resume_text or ""
                base_ts = base_consultant.updated_at or datetime.now(timezone.utc)
                response_data.insert(0, ResumeResponse(
                    id=-1,
                    user_id=base_target_user_id,
                    requirement_id=None,
                    title="Base Resume",
                    target_role="From profile",
                    job_description=None,
                    data={},
                    s3_key=None,
                    s3_url=None,  # resolved on demand via GET /api/resume/base/download
                    ats_score=None,
                    status="base",
                    download_count=0,
                    last_downloaded=None,
                    created_at=base_ts,
                    updated_at=base_ts,
                    is_base=True,
                ))
                total += 1

    # --- JD match vs the requirement being applied to (Apply screen) ---
    # Scored live per requirement; the stored ats_score is vs the JD each
    # resume was generated for, so it can't be used to filter here.
    if requirement_id:
        import time
        import logging
        t0 = time.perf_counter()
        try:
            jd_skills, jd_role = await _requirement_jd_skills(db, requirement_id)
            if jd_skills:
                from phase6 import build_skill_matchers
                matchers = build_skill_matchers(jd_skills)  # once per JD
                for item in response_data:
                    if item.is_base:
                        text = base_resume_text
                    else:
                        # Resume CONTENT only — the title/target role is
                        # usually the JD role name ("Java Developer") and
                        # would count "Java" as matched for free.
                        parts: list = []
                        _flatten_resume_text(item.data or {}, parts)
                        text = " ".join(parts)
                    if not text.strip():
                        continue  # nothing to score — UI falls back to ATS chip
                    score, matched_n, missing = _score_resume_vs_jd(text, matchers)
                    item.jd_match_score = score
                    item.jd_matched_count = matched_n
                    item.jd_total = len(matchers)
                    item.jd_missing = missing[:3]
                # Base stays first; the rest best JD match first.
                base_items = [i for i in response_data if i.is_base]
                others = sorted(
                    (i for i in response_data if not i.is_base),
                    key=lambda i: i.jd_match_score or 0,
                    reverse=True,
                )
                response_data = base_items + others
        except Exception as e:
            from error_logger import log_db_error
            await log_db_error(stage="jd_match_scoring", error=e)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        response.headers["X-Score-Ms"] = str(elapsed_ms)

        # PERF: Apply screen only needs title/role/dates/scores — drop the
        # full resume JSON and JD text from the payload (scored above).
        for item in response_data:
            d = item.data or {}
            item.has_structured_data = any(k != "raw_text" for k in d.keys())
            item.data = {}
            item.job_description = None
        logging.getLogger(__name__).info(
            "JD match: scored %d resumes for requirement %s in %s ms",
            len(response_data), requirement_id, elapsed_ms,
        )

    # One-resume-per-requirement rule: tell the Apply screen if this
    # consultant already has a generated resume for this requirement.
    existing_generated = None
    if requirement_id:
        target_uid = current_user.id if current_user.role == "CONSULTANT" else user_id
        if target_uid:
            ex = await _existing_generated_resume(db, target_uid, requirement_id)
            if ex is not None:
                existing_generated = _existing_generated_info(ex)
                for item in response_data:
                    if item.id == ex.id and item.jd_match_score is not None:
                        existing_generated["jd_match"] = item.jd_match_score
                        break

    return PaginatedResumes(
        data=response_data,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        existing_generated=existing_generated,
    )


@router.get("/base/text", response_model=BaseResumeTextDTO)
async def get_base_resume_text(
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if current_user.role == "CONSULTANT":
        target_user_id = current_user.id
    else:
        target_user_id = user_id or current_user.id
        
    resolved_id, target_user = await _resolve_target_user(target_user_id, current_user, db)
    
    consultant = (await db.execute(
        select(Consultant).where(Consultant.user_id == resolved_id)
    )).scalars().first()
    
    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found")
        
    filename = Path(consultant.base_resume_file_path).name if consultant.base_resume_file_path else None
    
    return BaseResumeTextDTO(
        text=consultant.base_resume_text or "",
        filename=filename
    )


@router.put("/base/text")
async def update_base_resume_text(
    request: BaseResumeTextUpdateRequest,
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if current_user.role == "CONSULTANT":
        target_user_id = current_user.id
    else:
        target_user_id = user_id or current_user.id
        
    resolved_id, target_user = await _resolve_target_user(target_user_id, current_user, db)
    
    consultant = (await db.execute(
        select(Consultant).where(Consultant.user_id == resolved_id)
    )).scalars().first()
    
    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found")
        
    consultant.base_resume_text = request.text
    # The structured JSON editor (GET/PUT /base/content) must not keep
    # showing whatever was parsed before this plain-text edit — clear it
    # so its backfill re-parses the NEW text next time that page loads
    # (same reasoning as the upload endpoint in phase3.py).
    consultant.base_resume_content = None
    # BUG FIX: this endpoint only ever updated base_resume_text (the plain
    # text used for AI tailoring/matching) — the actual file streamed back
    # by GET /base/download reads consultant.base_resume_file_path, which
    # was never touched here. Edits saved on this page had no effect on
    # what "Download" served; it kept returning the exact original
    # uploaded file forever. Base resumes are DOCX-only (see phase3.py's
    # ALLOWED_RESUME_TYPES), so regenerate a DOCX from the edited text and
    # overwrite the file in place — same path/filename, so every other
    # place that already stores or serves base_resume_file_path keeps
    # working unchanged.
    import io
    from docx import Document
    def _build_docx() -> bytes:
        doc = Document()
        for line in (request.text or "").split("\n"):
            doc.add_paragraph(line)
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    try:
        docx_bytes = await asyncio.to_thread(_build_docx)
        stored = consultant.base_resume_file_path
        await db.commit()  # BE-5: saves the text and frees the database before the upload
        _trigger_consultant_rematch(consultant.id)
        if stored and os.path.isfile(stored):
            # Locally stored file — how every current upload is stored (see
            # phase3.py's _save_resume_file). Some records predate the
            # DOCX-only upload restriction and still end in .pdf — force
            # the extension to .docx and drop the old file rather than
            # writing DOCX bytes under a stale .pdf name, which would
            # mislabel the media_type the download endpoint serves.
            # S3-ONLY FIX: no longer rewrites the file on the server disk.
            # Upload to Spaces; the legacy local copy is deleted only after
            # the upload succeeds.
            # Re-upload under a .docx key so a pre-migration .pdf key
            # doesn't end up mislabeled the same way as the local case.
            key = stored if stored.lower().endswith(".docx") else str(Path(stored).with_suffix(".docx"))
            # PERF FIX: blocking boto3 upload off the event loop.
            if await asyncio.to_thread(
                upload_file_to_s3,
                io.BytesIO(docx_bytes), key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ):
                consultant.base_resume_file_path = key
                try:
                    os.remove(stored)
                except OSError:
                    pass
            else:
                raise RuntimeError(f"Failed to upload base resume to DigitalOcean Spaces: {key}")
        else:
            # No file on record yet (text entered without ever uploading a
            # file) — generate the DOCX and upload it to DigitalOcean Spaces.
            key = f"uploads/resumes/{consultant.id}/{uuid.uuid4().hex}.docx"
            uploaded = await asyncio.to_thread(
                upload_file_to_s3,
                io.BytesIO(docx_bytes),
                key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            if not uploaded:
                raise RuntimeError(f"Failed to upload generated base resume to DigitalOcean Spaces: {key}")
            consultant.base_resume_file_path = key
    except Exception as e:
        # Don't fail the save over a DOCX regen hiccup — base_resume_text
        # itself already committed below and still powers AI tailoring.
        print(f"Base resume DOCX regeneration on save failed for consultant {consultant.id}: {e}")
        from error_logger import log_db_error
        await log_db_error(
            stage="base_resume_docx_regen_on_save",
            error=e,
            source_type="consultant",
            source_id=str(consultant.id),
        )
    await db.commit()
    return {"success": True, "message": "Base resume text updated successfully"}


@router.get("/base/content", response_model=BaseResumeContentDTO)
async def get_base_resume_content(
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Structured counterpart to GET /base/text — powers the rich JSON + preview
    Base Resume editor (mirrors GET .../resume/content in phase6.py for
    tailored resumes). Same auth/resolution as /base/text.
    """
    if current_user.role == "CONSULTANT":
        target_user_id = current_user.id
    else:
        target_user_id = user_id or current_user.id

    resolved_id, target_user = await _resolve_target_user(target_user_id, current_user, db)

    consultant = (await db.execute(
        select(Consultant).where(Consultant.user_id == resolved_id)
    )).scalars().first()

    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found")

    filename = Path(consultant.base_resume_file_path).name if consultant.base_resume_file_path else None

    # BACKFILL: consultants whose base resume predates this structured
    # editor only have base_resume_text (plain text) — base_resume_content
    # is null, which would show a blank {} editor even though a real
    # resume exists.
    #
    # ORDER FIX: this used to try the AI parser first and only fall back
    # to the free heuristic parser after it failed — meaning every page
    # load for a not-yet-backfilled consultant blocked on a real network
    # call to Anthropic (up to the 30s timeout below) before the page
    # could render at all. That's exactly why loading felt inconsistent
    # ("sometimes opens, sometimes stuck") — fast for already-backfilled
    # consultants, but genuinely slow (not actually hung) for ones still
    # waiting on that AI round-trip. Since these base resumes reliably
    # follow one template, try the free, synchronous, near-instant
    # heuristic parser FIRST — the common case now resolves immediately
    # — and only reach for the AI parser as a fallback when the text
    # doesn't match that template at all.
    if not consultant.base_resume_content and (consultant.base_resume_text or "").strip():
        try:
            heuristic_data = _heuristic_parse_resume_text(consultant.base_resume_text)
            if heuristic_data:
                consultant.base_resume_content = heuristic_data
                await db.commit()
        except Exception as e:
            print(f"Base resume content backfill (heuristic) failed for consultant {consultant.id}: {e}")

    if not consultant.base_resume_content and (consultant.base_resume_text or "").strip():
        from claude_service import parse_resume_text_to_structured_data
        await db.commit()  # BE-5: no open transaction while Claude is called
        try:
            # asyncio.to_thread runs the blocking Anthropic call on a
            # worker thread so it doesn't freeze the event loop (and
            # every other request the backend is serving) while it's in
            # flight — see claude_service.py for the 30s timeout that
            # bounds how long this can take.
            parsed_data, rate_limits, usage_info = await asyncio.to_thread(
                parse_resume_text_to_structured_data, consultant.base_resume_text
            )
            if rate_limits:
                await save_openai_rate_limits(db, rate_limits)
            if usage_info:
                # usage_info is only non-None when the AI call actually
                # succeeded — only THEN persist the result. Otherwise
                # parsed_data is just its blank "Automatic parsing was
                # unavailable..." skeleton (e.g. ANTHROPIC_API_KEY
                # missing/invalid, no credits, or a transient API error)
                # — saving that would look identical to a completed
                # backfill and permanently block every future retry.
                # Leave it unsaved so the next GET tries again.
                from phase8_ai_usage_service import log_ai_usage
                await log_ai_usage(
                    db,
                    purpose="base_resume_backfill",
                    model="claude-sonnet-4-6",
                    input_tokens=usage_info["input_tokens"],
                    output_tokens=usage_info["output_tokens"],
                    consultant_id=str(resolved_id),
                )
                consultant.base_resume_content = parsed_data
                await db.commit()
            else:
                print(f"Base resume content backfill returned no usage_info (AI call unavailable) for consultant {consultant.id}.")
        except Exception as e:
            # Don't fail the read over a backfill hiccup — the next GET
            # will just retry both parsers.
            print(f"Base resume content backfill (AI) failed for consultant {consultant.id}: {e}")
            from error_logger import log_db_error
            await log_db_error(
                stage="base_resume_content_backfill",
                error=e,
                source_type="consultant",
                source_id=str(consultant.id),
            )

    content = await build_base_resume_content(db, consultant)
    return BaseResumeContentDTO(
        content=content,
        filename=filename,
    )


@router.put("/base/content")
async def update_base_resume_content(
    request: BaseResumeContentUpdateRequest,
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Structured counterpart to PUT /base/text (same bug-fix shape: the DOCX
    served by GET /base/download must stay in sync with what was last
    saved here). Regenerates the DOCX via phase6.py's _generate_docx —
    the same builder tailored/uploaded resumes use — so the downloaded
    file matches the ResumeRichPreview format the user edits against.
    Also re-derives base_resume_text so AI tailoring/matching keep working
    unchanged; neither base_resume_text nor base_resume_file_path's
    resolution logic elsewhere is touched.
    """
    if current_user.role == "CONSULTANT":
        target_user_id = current_user.id
    else:
        target_user_id = user_id or current_user.id

    resolved_id, target_user = await _resolve_target_user(target_user_id, current_user, db)

    consultant = (await db.execute(
        select(Consultant).where(Consultant.user_id == resolved_id)
    )).scalars().first()

    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found")

    resume_data = dict(request.content or {})

    # BUG FIX: (value.get("name") or "").strip() only protects against a
    # missing/empty "name" — if it's present but not a plain string, the
    # `or ""` never triggers (a non-empty dict/list is truthy) and
    # .strip() still runs directly on the non-string value. str(...)
    # first makes this safe regardless of shape.
    name_val = str(resume_data.get("name") or "").strip()
    if name_val:
        consultant.full_name = name_val
    if resume_data.get("phone") is not None:
        consultant.phone = resume_data.get("phone") or None
    if resume_data.get("location") is not None:
        consultant.current_location = resume_data.get("location") or None
    if resume_data.get("linkedin") is not None:
        consultant.linkedin_url = resume_data.get("linkedin") or None
    if "education" in resume_data:
        consultant.education = resume_data.get("education") or []

    summary_val = resume_data.get("career_objective")
    if summary_val is None:
        summary_val = resume_data.get("summary")
    if summary_val is not None and consultant.user_id:
        user_row_result = await db.execute(select(User).where(User.id == consultant.user_id))
        user_row = user_row_result.scalar_one_or_none()
        if user_row:
            info = dict(user_row.resume_info or {})
            info["summary"] = summary_val
            user_row.resume_info = info

    # UPDATED (secondary_skills column removed): every skill saved here —
    # whether starred (isPrimary) or not — now goes into the single
    # primary_skills column. The isPrimary tag/legacy category bucket is
    # no longer used to split skills into two stored columns; it only
    # still drives the star icon shown in Technical Proficiencies.
    tech_rows = resume_data.get("technical_proficiencies") or []
    all_bits = []
    for row in tech_rows:
        if not isinstance(row, dict):
            continue
        skills_val = row.get("skills")

        items = skills_val if isinstance(skills_val, list) else (
            [s.strip() for s in (skills_val or "").split(",") if s.strip()]
        )
        for item in items:
            if isinstance(item, dict):
                name = (item.get("name") or "").strip()
                if not name:
                    continue
                all_bits.append(name)
            else:
                name = (item or "").strip()
                if not name:
                    continue
                all_bits.append(name)
    if all_bits:
        # Dedupe while preserving order — a skill could appear in more
        # than one row.
        seen = set()
        deduped = []
        for b in all_bits:
            if b.lower() not in seen:
                seen.add(b.lower())
                deduped.append(b)
        consultant.primary_skills = ", ".join(deduped)

    incoming_experience = resume_data.get("experience") or []
    existing_rows_result = await db.execute(
        select(ConsultantExperience).where(ConsultantExperience.consultant_id == consultant.id)
    )
    existing_by_id = {e.id: e for e in existing_rows_result.scalars().all()}
    seen_ids = set()
    reconciled_experience = []

    for idx, item in enumerate(incoming_experience):
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        exp_id = None
        if raw_id not in (None, "", "new"):
            try:
                exp_id = int(raw_id)
            except (TypeError, ValueError):
                exp_id = None

        start_date, end_date, is_present = _parse_resume_editor_dates(item.get("start"), item.get("end"))
        bullets = item.get("bullets") or []
        # New rows have no existing Achievements block to preserve.
        responsibilities, achievements = _split_bullets_for_save(bullets, None)
        technologies = item.get("technologies") or []

        if exp_id is not None and exp_id in existing_by_id:
            exp = existing_by_id[exp_id]
            exp.client_name = item.get("client") or exp.client_name
            exp.role_title = item.get("role") or exp.role_title
            exp.location = item.get("location")
            if "project" in item:
                exp.project_title = (item.get("project") or "").strip() or None
            if start_date is not None:
                exp.start_date = start_date
            # BUG FIX: is_present MUST be assigned before end_date —
            # models.py's @validates("end_date") discards the end date
            # while the row is still marked is_present, so changing a
            # "Present" role to a real end date used to lose that date.
            # (Same fix as phase3.py's update_experience.)
            exp.is_present = is_present
            exp.end_date = end_date
            exp.technologies = technologies
            # Keep the role's existing Achievements block intact when its
            # lines are still the tail of the bullet list; otherwise every
            # line goes to Responsibilities (nothing is lost).
            exp.responsibilities, exp.achievements = _split_bullets_for_save(
                bullets, exp.achievements
            )
            exp.sort_order = idx
            seen_ids.add(exp_id)
            reconciled_experience.append(item)
        else:
            new_exp = ConsultantExperience(
                consultant_id=consultant.id,
                client_name=item.get("client") or "",
                role_title=item.get("role") or "",
                start_date=start_date or date.today().replace(day=1),
                end_date=end_date,
                is_present=is_present,
                location=item.get("location"),
                project_title=(item.get("project") or "").strip() or None,
                # BUG FIX ("Save Changes does nothing" when editing a role
                # added from the Base Resume editor in the Work Experience
                # drawer): this reconciler never set work_mode, leaving it
                # NULL. The drawer's Zod schema requires workMode to be one
                # of REMOTE/HYBRID/ONSITE with no null/optional case, and
                # renders no error message for that field, so a NULL value
                # failed validation silently on submit — the button click
                # produced no visible feedback at all. Default to REMOTE
                # here, matching the drawer's own "Add Experience" default.
                work_mode="REMOTE",
                technologies=technologies,
                responsibilities=responsibilities,
                achievements=achievements,
                sort_order=idx,
            )
            db.add(new_exp)
            await db.flush()
            seen_ids.add(new_exp.id)
            reconciled_experience.append({**item, "id": str(new_exp.id)})

    for old_id, old_exp in existing_by_id.items():
        if old_id not in seen_ids:
            await db.delete(old_exp)

    # Experience is always current/most recent first (see
    # experience_order.py) regardless of the order it was arranged in the
    # editor: renumber the rows chronologically, then put the saved
    # base-resume entries in that same order so the DOCX matches.
    await db.flush()
    ordered_rows = await renumber_experiences_chronologically(db, consultant.id)
    _rank = {str(e.id): i for i, e in enumerate(ordered_rows)}
    reconciled_experience.sort(key=lambda it: _rank.get(str(it.get("id")), len(_rank)))

    resume_data["experience"] = reconciled_experience

    consultant.base_resume_content = resume_data
    consultant.base_resume_text = _flatten_base_resume_content_to_text(resume_data)

    # Same DOCX rebuild logic sync_base_resume_text's background task now
    # also uses — extracted into _regenerate_base_resume_docx_file so the
    # two call sites can't drift apart. This one still runs inline/awaited
    # (not backgrounded) since this IS the explicit "save my edits" action
    # on this specific screen — the person expects Save to mean the file
    # is actually updated by the time it returns, not "eventually."
    await _regenerate_base_resume_docx_file(db, consultant, resume_data)

    # BUG FIX: this was indented inside the `except` above, so it only
    # ran when DOCX regeneration failed — on the normal success path
    # every profile/experience field written earlier in this function
    # (name, phone, location, LinkedIn, education, skills, the full
    # experience reconciliation, base_resume_content, base_resume_text)
    # was silently discarded, never reaching the database, even though
    # the response below still claimed success. Commit needs to happen
    # unconditionally — whether or not the DOCX step itself succeeded.
    await db.commit()
    _trigger_consultant_rematch(consultant.id)  # skills and experience may have changed
    return {"success": True, "message": "Base resume content updated successfully"}


@router.get("/base/download")
async def download_base_resume(
    user_id: Optional[int] = None,
    # BUG FIX ("view keeps downloading" — same root cause and same fix as
    # phase7.py's download_application_resume): a browser can only render
    # a PDF or image inline on its own. For a .docx base resume, there is
    # no in-browser renderer at all — avoiding "attachment" headers isn't
    # enough, the browser still has nothing to show it with and falls
    # back to a download regardless. force_stream=False (View) now
    # returns a presigned Spaces URL as JSON when the file is in object
    # storage, for the frontend to hand to Google's Docs Viewer (whose
    # own servers fetch it — browser CORS never applies there).
    # force_stream=True (the actual Download button) always streams real
    # bytes through this same-origin endpoint, since a presigned URL
    # fetched directly by the browser fails — this bucket has no CORS
    # policy allowing that.
    force_stream: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Stream the consultant's BASE resume (from their profile) on demand.

    Declared before /{id}/download so "base" is never parsed as an int id.

    Resolves consultants.base_resume_file_path at request time rather than
    embedding a presigned URL in the list response. Presigned URLs are a
    snapshot: they break when the file is replaced (old key deleted ->
    NoSuchKey) and expire after an hour. Reading fresh on each click removes
    both failure modes and needs no cache invalidation anywhere.

    Tolerates BOTH storage formats so records written before the Spaces
    migration keep working: a value that resolves to a real file on disk is
    streamed from disk, anything else is treated as a Spaces object key.
    """
    # Role scoping mirrors the base-resume injection in list_resumes().
    if current_user.role == "CONSULTANT":
        target_user_id = current_user.id
    elif current_user.role == "ADMIN":
        target_user_id = user_id or current_user.id
    elif current_user.role == "RECRUITER":
        if not user_id or user_id == current_user.id:
            target_user_id = current_user.id
        else:
            target_consultant = (await db.execute(
                select(Consultant).where(Consultant.user_id == user_id)
            )).scalars().first()
            if not target_consultant:
                raise HTTPException(status_code=404, detail="Consultant not found")
            # BUG FIX ("selecting Base Resume as an unassigned recruiter
            # shows 'Consultant not assigned to this recruiter', but
            # generated/uploaded resumes attach fine"): this used its own
            # hard-coded active-RecruiterConsultant check, ignoring
            # RECRUITER_CAN_TARGET_ANY_CONSULTANT. Every other Apply-flow
            # endpoint (list, /base/content, /base/text, resume download)
            # goes through _recruiter_target_scope(), which honours that
            # flag. Use the same rule here so they all agree; with the
            # flag off it falls back to the active-assignment rule.
            allowed = (await db.execute(
                select(Consultant.id).where(
                    Consultant.id == target_consultant.id,
                    _recruiter_target_scope(current_user.id),
                )
            )).scalar_one_or_none()
            if not allowed:
                raise HTTPException(status_code=403, detail="Consultant not assigned to this recruiter")
            target_user_id = user_id
    else:
        target_user_id = current_user.id

    consultant = (await db.execute(
        select(Consultant).where(Consultant.user_id == target_user_id)
    )).scalars().first()

    if not consultant or not consultant.base_resume_file_path:
        raise HTTPException(status_code=404, detail="No base resume uploaded yet.")

    await _ensure_base_resume_style(db, consultant)
    stored = consultant.base_resume_file_path
    print(f"[base-resume-view-debug] stored={stored!r} isfile={os.path.isfile(stored) if stored else 'N/A'}")
    ext = os.path.splitext(stored)[1].lower()
    media_type = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext == ".docx" else "application/pdf"
    )
    display_name = f"{(consultant.full_name or 'consultant').strip().replace(' ', '_')}_base_resume{ext or '.pdf'}"

    # View now always serves the real stored file as-is (DOCX stays
    # DOCX — no on-demand PDF conversion). force_stream still exists to
    # force real bytes through this same-origin endpoint for the actual
    # Download button, same as before.
    #
    # BUG FIX ("view directly downloads instead of previewing" for a
    # local, pre-Spaces base resume): a local file has no presigned URL
    # to hand to Google's Docs Viewer, and a browser has no built-in
    # renderer for DOCX regardless of Content-Disposition, so serving it
    # as raw bytes here always just triggered a download prompt — never
    # an actual in-browser preview. Upload it to Spaces on the fly (view
    # path only — force_stream/the real Download button below still
    # gets the untouched original bytes) so it gets a real presigned URL
    # and goes through the same viewer routing as an already-migrated
    # base resume.
    try:
        if os.path.isfile(stored):
            # BUG FIX ("View works, then intermittently fails with 'file not
            # available'"): every profile save fires a BACKGROUND task
            # (sync_base_resume_text -> _regen_in_background) that rewrites
            # this exact local file. If a View request's read landed while
            # that background write was in progress, Windows raises a
            # PermissionError (an OSError) because the file is locked by
            # the other process. That was being silently swallowed by the
            # bare `except OSError: pass` below, which then fell through
            # to `generate_presigned_url(stored)` -- but `stored` here is a
            # LOCAL FILESYSTEM PATH, not an S3 key. generate_presigned_url
            # doesn't verify the object exists; it happily signs a URL for
            # a Spaces object that was NEVER uploaded, and that broken URL
            # got returned as if it were legitimate. Google's viewer then
            # 404s trying to fetch it, which is exactly the "file wasn't
            # available on site" error being seen.
            # Fix: retry the local read a few times (the concurrent write
            # is brief) instead of silently misreading a local path as a
            # remote object key.
            body = None
            for attempt in range(4):
                try:
                    with open(stored, "rb") as fh:
                        body = fh.read()
                    break
                except OSError:
                    if attempt < 3:
                        await asyncio.sleep(0.3 * (attempt + 1))
            if body is None:
                # Still locked after retrying -- tell the frontend to try
                # again shortly rather than returning a URL for an object
                # that doesn't exist.
                raise HTTPException(
                    status_code=503,
                    detail="Your resume is being updated — please try View again in a moment.",
                )
            if not force_stream:
                import hashlib
                content_tag = hashlib.sha256(body).hexdigest()[:16]
                temp_s3_key = f"users/{target_user_id}/base-resume-view-temp/{content_tag}{ext or '.docx'}"
                # BUG FIX ("View works once, then fails / 'file not available'
                # on the next click"): this upload is an outbound HTTPS call
                # to DigitalOcean Spaces, same as every other network call in
                # this app — a single transient network hiccup (the same
                # Wi-Fi-related TLS flakiness already seen on the Postgres
                # connection) made upload_file_to_s3 return False just once,
                # which silently fell through to raw DOCX bytes below. The
                # browser has no built-in DOCX renderer, so that always
                # LOOKS like a broken/missing file even though nothing is
                # actually missing — it's just an unretried network blip.
                # Retrying a couple of times before giving up costs at most
                # a second or two and matches the retry approach already
                # used for the DB connection at startup.
                uploaded = False
                presigned = ""
                for attempt in range(3):
                    uploaded = await asyncio.to_thread(upload_file_to_s3, io.BytesIO(body), temp_s3_key, media_type)
                    print(f"[base-resume-view-debug] attempt={attempt} temp_s3_key={temp_s3_key} uploaded={uploaded}")
                    if uploaded:
                        presigned = generate_presigned_url(temp_s3_key)
                        print(f"[base-resume-view-debug] presigned_url={presigned!r}")
                        if presigned:
                            break
                    if attempt < 2:
                        await asyncio.sleep(0.75 * (attempt + 1))
                if presigned:
                    return {"url": presigned, "filename": display_name, "mimeType": media_type}
                # Upload failed for some reason — fall through and serve
                # the raw bytes below so viewing still degrades to a
                # download rather than breaking outright.
            return Response(
                content=body,
                media_type=media_type,
                headers={"Content-Disposition": f'inline; filename="{display_name}"'},
            )
    except HTTPException:
        raise
    except OSError:
        pass

    # NOTE: this fallback path is only reached when `stored` was never a
    # local file to begin with (os.path.isfile(stored) was False from the
    # start, e.g. it's a genuine Spaces object key) -- NOT for a local
    # file that failed to read, which is now handled above and never
    # falls through to here.
    #
    # BUG FIX ("View downloads/shows 'file wasn't available', but works
    # on the very next click" — persisting even after the frontend added
    # its own retry-on-503): that frontend retry only ever fires for the
    # LOCAL-FILE branch above, which is a dev/legacy path. In production,
    # consultants.base_resume_file_path is already an S3 key by the time
    # anyone edits their profile (see the PERF FIX comment on
    # _regenerate_base_resume_docx_file above), so every real request
    # here was hitting THIS branch — which had no retry protection at
    # all. generate_presigned_url() happily signs a URL for a key
    # regardless of whether an object actually exists at it yet; the
    # background regen (_regen_in_background) can still be mid-upload
    # (or, for a consultant's very first-ever regen, hasn't uploaded
    # anything at that key at all yet) when a View request lands, and
    # Google's viewer then 404s trying to fetch that URL — the literal
    # "file wasn't available on site" being seen. Verify the object is
    # actually there first (a HEAD request, same call already used for
    # attachment sizes in the Email Preview modal), with the same brief
    # retry-then-503 shape as the local-file branch above, so a request
    # that lands mid-regen gets a 503 the frontend already knows to
    # retry — instead of a 200 pointing at a URL that's about to 404.
    # Applies to BOTH View and the real Download button (force_stream) —
    # download_file_from_s3 below has exactly the same race otherwise.
    size = None
    for attempt in range(4):
        size, _ = await asyncio.to_thread(get_s3_file_metadata, stored)
        if size is not None:
            break
        if attempt < 3:
            await asyncio.sleep(0.3 * (attempt + 1))
    if size is None:
        raise HTTPException(
            status_code=503,
            detail="Your resume is being updated — please try View again in a moment.",
        )

    if not force_stream:
        presigned = generate_presigned_url(stored)
        print(f"[base-resume-view-debug] (S3-key branch) stored={stored!r} presigned_url={presigned!r}")
        if presigned:
            return {"url": presigned, "filename": display_name, "mimeType": media_type}

    body, content_type = await asyncio.to_thread(download_file_from_s3, stored)
    if body is None:
        raise HTTPException(
            status_code=404,
            detail="Base resume file is missing from storage. Please re-upload it in your profile.",
        )

    return Response(
        content=body,
        media_type=content_type or media_type,
        headers={"Content-Disposition": f'inline; filename="{display_name}"'},
    )


@router.get("/consultants")
async def get_consultants_for_resumes(
    # BUG FIX: the Requirements page's "Apply" link (unlike Pending
    # Applications, which already carries a specific consultantId) opens
    # ApplyToRequirementPage with no consultant context at all, so its
    # dropdown showed EVERY consultant in the system — including ones with
    # no relevance to that requirement. Optional requirement_id restricts
    # the list to consultants actually matched to that specific
    # requirement (RequirementConsultantMatch), same source the
    # Requirements table's own "Matched Consultants" column already uses.
    requirement_id: int = None,
    # Apply page with no consultant pre-selected: if the requirement has no
    # MATCHING consultants, return the full roster instead of [] so it can
    # still be applied to manually.
    fallback_to_all: bool = False,
    # Apply page opened for one consultant (Pending Applications / consultant
    # filter): return only that consultant (still role-scoped below).
    consultant_id: int = None,
    # Requirements page candidate filter: recruiters get the same full list
    # as an admin instead of only their assigned roster.
    all_consultants: bool = False,
    # Apply page (admin/recruiter, no consultant pre-selected): list EVERY
    # eligible consultant instead of only the ones matched to
    # requirement_id, with the matched ones sorted first (each row still
    # carries matched=True/False). Ignored for the consultant role and
    # whenever consultant_id is given.
    include_all: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    def map_user_consultant(u, c):
        # BUG FIX: was reading u.skills (User.skills, a JSONB column that
        # nothing in the consultant-profile flow ever writes to — profile
        # edits, resume generation, and matching all read/write
        # Consultant.primary_skills instead, see phase3.py/phase6.py/
        # resume_router.py's own resume-building code). Real consultants
        # therefore showed up with an empty skills list here, which fed
        # straight into ApplyToRequirementPage's {skills} template fill
        # and silently fell back to "relevant technologies" even when the
        # consultant had skills on file. Prefer primary_skills split
        # into a list; keep u.skills as a last-resort fallback for any
        # user row that predates Consultant.
        consultant_skills = [
            s.strip()
            for s in (c.primary_skills or "").split(",")
            if s.strip()
        ] if c else []
        # BUG FIX (message-template {Candidate Name} / {Location} / {LinkedIn
        # URL} not matching the profile): the profile page saves Full Name /
        # Location / LinkedIn URL onto the Consultant row (and mirrors them
        # into User.resume_info) -- User.full_name is only the sign-up name and
        # can differ. Read the profile values first; resume_info is the
        # fallback for rows whose Consultant columns were never filled.
        _ri = u.resume_info if isinstance(getattr(u, "resume_info", None), dict) else {}
        _profile_full_name = ((c.full_name if c else None) or _ri.get("full_name") or "").strip()
        return {
            "id": u.id, # Keep id for backward compatibility (maps to user_id)
            "user_id": u.id,
            "consultant_id": c.id if c else None,
            # Profile "Full Name" (additive field used by the template fill).
            "full_name": _profile_full_name,
            "name": u.full_name or u.email,
            "email": u.email,
            "skills": consultant_skills or u.skills,
            # Consultant profile is the source of truth for years of
            # experience (it's what the consultant/admin edit); the older
            # User.experience_years is only a fallback.
            "experience_years": (c.total_experience_years if c and c.total_experience_years else None)
                                or u.experience_years or 0,
            # For the message-template {Location} / {Visa Status} /
            # {LinkedIn URL} fills and the Apply page's signature preview
            # (which already read linkedin_url/phone but never got them).
            "current_location": (c.current_location if c else None) or _ri.get("location") or "",
            "work_authorization": (c.work_authorization if c else None) or "",
            "linkedin_url": (c.linkedin_url if c else None) or u.linkedin_url or _ri.get("linkedin") or "",
            "phone": (c.phone if c else None) or _ri.get("phone") or "",
            # Additive: lets the Apply page show "Gmail not connected" before
            # sending. Service-account-domain senders go through the service
            # account and need no personal Gmail connection.
            "gmail_connected": bool(
                (c.gmail_connected if c else False)
                or is_service_account_email(u.email)
            ),
        }

    matched_consultant_ids = None
    if consultant_id:
        matched_consultant_ids = [consultant_id]
    elif requirement_id:
        from models import RequirementConsultantMatch

        # BUG FIX ("Select Candidate" in Compose Mail could show a
        # consultant the matching engine explicitly disqualified):
        # status != "REJECTED" let NOT_ELIGIBLE and APPLIED rows through
        # too, not just real current matches — a different, looser rule
        # than every other screen in the app (Requirements, Pending
        # Applications, the consultant's own view all use
        # status == "MATCHING"). Aligned to the same single rule so a
        # candidate who's a valid match on the Requirements page is
        # exactly who's selectable here, no more and no less.
        rcm_result = await db.execute(
            select(RequirementConsultantMatch.consultant_id).where(
                RequirementConsultantMatch.requirement_id == requirement_id,
                RequirementConsultantMatch.status == "MATCHING",
            )
        )
        matched_consultant_ids = list({row[0] for row in rcm_result.all()})
        if not matched_consultant_ids:
            if fallback_to_all or (include_all and current_user.role in ("ADMIN", "RECRUITER")):
                matched_consultant_ids = None  # no matches → show every candidate
            else:
                return []

    _matched_set = set(matched_consultant_ids or []) if (requirement_id and not consultant_id) else set()

    # PERF: the dropdown needs only these columns — skip the heavy ones
    # (base_resume_text / base_resume_content / education JSON etc.).
    _lite = (
        load_only(User.id, User.full_name, User.email, User.skills, User.experience_years,
                  User.resume_info, User.linkedin_url),
        load_only(Consultant.id, Consultant.user_id, Consultant.full_name, Consultant.primary_skills,
                  Consultant.total_experience_years, Consultant.current_location,
                  Consultant.work_authorization, Consultant.linkedin_url, Consultant.phone,
                  Consultant.gmail_connected),
    )

    # include_all (admin/recruiter Apply page): keep _matched_set above for
    # the matched flag, but stop restricting the query to matched ids, and
    # order matched consultants first (then A-Z within each group).
    _list_all_with_matched_first = bool(
        include_all
        and requirement_id
        and not consultant_id
        and current_user.role in ("ADMIN", "RECRUITER")
    )
    if _list_all_with_matched_first:
        matched_consultant_ids = None

    def _matched_first(rows):
        if not _list_all_with_matched_first:
            return rows
        return sorted(rows, key=lambda r: (not r.get("matched"), (r.get("name") or "").lower()))

    # BUG FIX (recruiter's Apply screen: "Select candidate" missing and the
    # whole form greyed out): the fallback above only fires when NO consultant
    # in the whole system matches the requirement. For a recruiter, matched
    # consultants who belong to OTHER recruiters still counted, so this
    # recruiter's scoped list came back empty — no candidate picker, form
    # locked. Now the fallback is decided AFTER role scoping: if none of the
    # matched consultants are visible to this admin/recruiter, show their
    # full (role-scoped) roster instead, same as the admin gets.
    if (
        matched_consultant_ids is not None
        and fallback_to_all
        and requirement_id
        and not consultant_id
        and current_user.role in ("ADMIN", "RECRUITER")
    ):
        visible_q = select(Consultant.id).where(
            Consultant.status == "ACTIVE",
            Consultant.id.in_(matched_consultant_ids),
        )
        if current_user.role == "RECRUITER":
            visible_q = visible_q.where(_recruiter_target_scope(current_user.id))
        if not (await db.execute(visible_q.limit(1))).first():
            matched_consultant_ids = None

    if current_user.role == "ADMIN":
        query = select(User, Consultant).join(Consultant, Consultant.user_id == User.id).where(
            User.role == "CONSULTANT",
            User.is_authorized == True,
            Consultant.status == "ACTIVE"
        )
        if matched_consultant_ids is not None:
            query = query.where(Consultant.id.in_(matched_consultant_ids))
        results = (await db.execute(query.options(*_lite))).all()
        return _matched_first(await _with_applied_flag(db, requirement_id, [map_user_consultant(u, c) for u, c in results], matched_ids=_matched_set))
    elif current_user.role == "RECRUITER" and RECRUITER_CAN_TARGET_ANY_CONSULTANT and all_consultants and not (requirement_id or consultant_id):
        query = select(User, Consultant).join(Consultant, Consultant.user_id == User.id).where(
            User.role == "CONSULTANT",
            User.is_authorized == True,
            Consultant.status == "ACTIVE",
        )
        results = (await db.execute(query.options(*_lite))).all()
        return await _add_profile_flags(db, [map_user_consultant(u, c) for u, c in results])
    elif current_user.role == "RECRUITER" and RECRUITER_CAN_TARGET_ANY_CONSULTANT and (requirement_id or consultant_id):
        # Apply screen: EXACTLY the admin rule — the consultants matched to
        # this requirement (whoever they are assigned to); if nobody matched,
        # every active consultant.
        query = select(User, Consultant).join(Consultant, Consultant.user_id == User.id).where(
            User.role == "CONSULTANT",
            User.is_authorized == True,
            Consultant.status == "ACTIVE",
        )
        if matched_consultant_ids is not None:
            query = query.where(Consultant.id.in_(matched_consultant_ids))
        results = (await db.execute(query.options(*_lite))).all()
        return _matched_first(await _with_applied_flag(
            db, requirement_id,
            [map_user_consultant(u, c) for u, c in results],
            matched_ids=_matched_set,
        ))
    elif current_user.role == "RECRUITER":
        consultant_users_query = select(Consultant.user_id).where(
            Consultant.status == "ACTIVE",
            _recruiter_consultant_scope(current_user.id)
        )
        query = select(User, Consultant).join(Consultant, Consultant.user_id == User.id).where(
            User.id.in_(consultant_users_query),
            User.role == "CONSULTANT",
            User.is_authorized == True,
            Consultant.status == "ACTIVE"
        )
        if matched_consultant_ids is not None:
            query = query.where(Consultant.id.in_(matched_consultant_ids))
        results = (await db.execute(query.options(*_lite))).all()
        return _matched_first(await _with_applied_flag(db, requirement_id, [map_user_consultant(u, c) for u, c in results], matched_ids=_matched_set))
    else:
        query = select(User, Consultant).join(Consultant, Consultant.user_id == User.id).where(
            User.id == current_user.id,
            User.role == "CONSULTANT",
            User.is_authorized == True,
            Consultant.status == "ACTIVE"
        )
        if matched_consultant_ids is not None:
            query = query.where(Consultant.id.in_(matched_consultant_ids))
        results = (await db.execute(query.options(*_lite))).all()
        return await _with_applied_flag(db, requirement_id, [map_user_consultant(u, c) for u, c in results], matched_ids=_matched_set)