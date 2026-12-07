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
from .skill_scoring import _ats_score, _build_resume_filename
from .docx_generator import _generate_docx_to_s3

SYSTEM_PROMPT = """You are a resume tailoring assistant. Your goal is to tailor the candidate's resume to the provided job description, targeting approximately an 80% match rate by optimizing terminology, emphasizing relevant experience, and reordering skills. 
You MUST use only the consultant base resume and structured experience provided.
Do not invent clients, projects, skills, certifications, titles, dates, or years of experience.
If the job description includes a skill not present in the consultant profile, mark it as missing instead of adding it.
Rephrase and improve wording to closely mirror the JD's terminology where truthful, reorder relevant skills to the top, and add 4-6 truthful bullets based on existing experience only. Do NOT hallucinate metrics.
CRITICAL: Do NOT add false or unsupported experience simply to force a higher match percentage.
Return structured JSON.

Return exactly this JSON structure with no markdown, no code fences, no extra text:
{
  "name": "string",
  "email": "string",
  "phone": "string",
  "summary": "string",
  "skills": ["skill1", "skill2"],
  "missing_skills": ["skill_not_in_profile"],
  "experience": [
    {
      "client": "string",
      "role": "string",
      "start": "string",
      "end": "string",
      "location": "string",
      "bullets": ["bullet1", "bullet2", "bullet3", "bullet4"]
    }
  ],
  "generation_notes": "string"
}"""


def _build_profile_resume_info(
    consultant: Consultant,
    experiences: List[ConsultantExperience],
    user_resume_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Assemble the resume_info payload for a consultant from BOTH data
    sources: the structured Consultant columns/ConsultantExperience rows,
    and the consultant.resume_info JSON blob ("My Resumes" flow). Used to
    actually call the AI, and to check profile completeness before we do.

    BUG FIX: this used to be built ONLY from primary_skills/secondary_skills
    (comma-separated text columns) and ConsultantExperience table rows —
    completely separate from consultant.resume_info, the JSON blob the "My
    Resumes" flow (resume_router.py) reads from. A consultant whose real
    profile data was entered/imported into that JSON blob (e.g. via the
    resume JSON import feature) but never duplicated into these separate
    structured fields would get an almost entirely empty resume_info here —
    no skills, no experience, no education, no certifications at all
    (education/certifications weren't sourced from anywhere in this
    function, structured or JSON) — which is exactly the shape of failure
    that produces a "resume is basically empty" result. Fall back to the
    JSON blob for anything the structured fields didn't provide, so both
    data sources actually work.
    """
    # ── Structured profile ────────────────────────────────────────────────
    # Key names mirror claude_service's internal mock_fallback shape so its
    # offline fallback still yields sensible data instead of placeholders.
    experience_payload: List[Dict[str, Any]] = []
    # Chronological (current/most recent first) — see experience_order.py.
    for exp in sort_experiences_chronologically(experiences):
        raw = f"{exp.responsibilities or ''}\n{exp.achievements or ''}"
        bullets = [ln.strip(" -*\u2022\t") for ln in re.split(r"[\r\n]+", raw) if ln.strip(" -*\u2022\t")]
        experience_payload.append(
            {
                "company": exp.client_name or "",
                "role": exp.role_title or "",
                "start_date": exp.start_date.strftime("%b %Y") if exp.start_date else "",
                "end_date": "Present"
                if exp.is_present
                else (exp.end_date.strftime("%b %Y") if exp.end_date else ""),
                "location": exp.location or "",
                "project": exp.project_title or "",
                "technologies": exp.technologies or [],
                "bullets": bullets,
            }
        )

    primary = [s.strip() for s in (consultant.primary_skills or "").split(",") if s.strip()]

    profile_json = user_resume_info if user_resume_info is not None else (getattr(consultant, "resume_info", None) or {})
    tech_stack_json = profile_json.get("tech_stack") or {}

    if not primary:
        primary = (
            (tech_stack_json.get("expert") or [])
            + (tech_stack_json.get("exposure") or [])
            + (tech_stack_json.get("familiar") or [])
        ) or profile_json.get("skills") or []

    if not experience_payload:
        experience_payload = [
            {
                "company": exp.get("company", ""),
                "role": exp.get("role", ""),
                "start_date": exp.get("start_date", ""),
                "end_date": exp.get("end_date", "Present"),
                "technologies": exp.get("tech_used", []),
                "bullets": exp.get("bullets", []),
            }
            for exp in profile_json.get("experience", [])
        ]

    return {
        "full_name": consultant.full_name or profile_json.get("full_name", ""),
        "email": consultant.email or profile_json.get("email", ""),
        "phone": consultant.phone or profile_json.get("phone", ""),
        "total_experience_years": float(consultant.total_experience_years)
        if consultant.total_experience_years is not None
        else profile_json.get("years_experience"),
        "work_authorization": consultant.work_authorization or profile_json.get("visa_type", ""),
        "current_location": consultant.current_location or profile_json.get("location", ""),
        # BUG FIX: every other field on this dict correctly prefers the
        # real Consultant column over the resume_info JSON fallback (see
        # full_name/email/phone/etc. above) — this one was the sole
        # exception, reading ONLY from profile_json and never checking
        # consultant.linkedin_url at all. A consultant who filled in
        # LinkedIn through the profile screen (which writes to that real
        # column) still failed the "Add LinkedIn to the profile" check and
        # never had it included in what's sent to the AI, even though it
        # genuinely was on file — just not in this JSON blob.
        "linkedin": consultant.linkedin_url or profile_json.get("linkedin", ""),
        "github": profile_json.get("github", ""),
        "tech_stack": {"expert": primary, "familiar": []},
        "skills": primary,
        "base_resume_text": consultant.base_resume_text or "",
        "experience": experience_payload,
        "education": consultant.education or profile_json.get("education") or profile_json.get("educational_background") or [],
        "certifications": profile_json.get("certifications") or [],
    }


async def _call_ai_tailoring(
    consultant: Consultant,
    experiences: List[ConsultantExperience],
    requirement: Requirement,
    matched_skills: List[str],
    missing_skills: List[str],
    db: Optional[AsyncSession] = None,
    user_resume_info: Optional[Dict[str, Any]] = None,
) -> dict:
    """
    Generate a tailored resume via Anthropic Claude (claude_service).

    MIGRATION NOTE: this previously called OpenAI directly. The rest of
    the platform (resume_router -> claude_service) standardised on Claude and
    OPENAI_API_KEY was never provisioned in any environment, so this code path
    failed for every consultant while "My Resumes" worked. Same JSON contract,
    one provider, one key to manage.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key or api_key.startswith("your_"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ANTHROPIC_API_KEY is not configured. Set it in .env to enable resume generation.",
        )

    if user_resume_info is None and db is not None and consultant.user_id:
        info_res = await db.execute(select(User.resume_info).where(User.id == consultant.user_id))
        user_resume_info = info_res.scalar_one_or_none() or {}

    resume_info = _build_profile_resume_info(consultant, experiences, user_resume_info)

    # Professional Summary = base resume's summary as-is (same source/
    # fallback as the Base Resume pane in resume_router).
    from resume_router import _build_base_career_objective  # lazy: avoid circular import
    base_summary = (user_resume_info or {}).get("summary") or ""
    resume_info["summary"] = base_summary or _build_base_career_objective(consultant)

    # ── Requirement context (preserves everything the old prompt carried) ──
    jd_context = f"""Role: {requirement.role}
Client: {requirement.client or 'Not specified'}
Location: {requirement.location or 'Not specified'}
Work Mode: {requirement.work_mode or 'Not specified'}
Employment Types: {', '.join(requirement.employment_types or []) or 'Not specified'}

JOB DESCRIPTION:
{requirement.job_description or 'No job description available.'}

MATCHED SKILLS (already in profile): {', '.join(matched_skills) or 'None'}
MISSING SKILLS (in JD, not in profile): {', '.join(missing_skills) or 'None'}"""

    # ── Call Claude off the event loop ────────────────────────────────────
    # generate_tailored_resume() is synchronous and blocks for the duration of
    # the HTTP call. Running it inline would freeze this uvicorn worker for
    # every other request, so it goes to a thread.
    #
    # BUG FIX: generate_tailored_resume() returns a 3-tuple
    # (result_json, rate_limits, usage_info) on every code path — success,
    # no-API-key, and the exception fallback all return three values. This
    # was only unpacking two, so EVERY call raised
    # "ValueError: too many values to unpack (expected 2)", caught by the
    # except block below and surfaced as a generic "AI service error"
    # regardless of whether generation would have actually succeeded.
    try:
        from phase3 import _detect_skills as _p3_detect, _SKILL_ALIASES as _p3_aliases
        from skill_augment import verify_detected_skills
        _parsed_skills = ((requirement.parsed_fields or {}).get("skills") if isinstance(requirement.parsed_fields, dict) else None) or []
        _jd_all_skills = list(dict.fromkeys([
            *_parsed_skills,
            *verify_detected_skills(requirement.job_description or "", _p3_detect(requirement.job_description or ""), _p3_aliases),
        ]))
        resume_data, rate_limits, usage_info = await asyncio.to_thread(
            generate_tailored_resume, resume_info, jd_context, requirement.role, _jd_all_skills or None,
        )
    except Exception as exc:  # noqa: BLE001 - surface any client/transport error
        logger.error("Claude resume generation failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"AI service error: {exc}")

    if not isinstance(resume_data, dict) or not resume_data.get("experience"):
        logger.error("Claude returned unusable payload: %r", resume_data)
        raise HTTPException(status_code=502, detail="AI returned malformed response. Please retry.")

    # claude_service swallows API errors and silently returns mock data.
    # Persisting that as a real resume would be worse than failing loudly.
    # NOTE: claude_service's mock-fallback marker text has changed at least
    # once ("AI generation was unavailable" vs "Mock generated" have both
    # been seen in generation_notes across deployments). Check for either
    # so this guard keeps working regardless of which claude_service
    # revision is actually deployed, instead of silently stopping working
    # if only one marker string is checked.
    _generation_notes = resume_data.get("generation_notes") or ""
    if "AI generation was unavailable" in _generation_notes or "Mock generated" in _generation_notes:
        logger.error(
            "Claude returned mock fallback (consultant_id=%s requirement_id=%s) - check ANTHROPIC_API_KEY",
            consultant.id, requirement.id,
        )
        raise HTTPException(
            status_code=502,
            detail="AI service is unavailable right now. Please retry in a moment.",
        )

    # Best-effort telemetry — powers the admin AI Usage screen. Never fatal.
    if db is not None and rate_limits:
        try:
            from phase8_ai_usage_service import save_openai_rate_limits
            await save_openai_rate_limits(db, rate_limits)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to persist Claude rate limits: %s", exc)

    return resume_data


def _validate_resume_output(resume_data: dict, consultant: Consultant) -> tuple[dict, str]:
    """
    Task 2: Reject skills not in consultant profile.
    Returns (validated_data, generation_notes).
    """
    notes = resume_data.get("generation_notes", "")
    profile_skills_lower = set(
        s.strip().lower()
        for s in (consultant.primary_skills or "").split(",")
        if s.strip()
    )

    # Skills skill_augment.py added on purpose for this requirement (shown
    # highlighted with a ✕ in review) are kept — only stray skills that
    # are neither in the profile nor in jd_added are rejected.
    jd_added_lower = {
        str(a.get("name", "")).strip().lower()
        for a in ((resume_data.get("jd_added") or {}).get("skills") or [])
        if isinstance(a, dict)
    }

    original_skills = resume_data.get("skills", [])
    validated_skills = []
    rejected_skills = []

    for skill in original_skills:
        if skill.strip().lower() in profile_skills_lower or skill.strip().lower() in jd_added_lower:
            validated_skills.append(skill)
        else:
            rejected_skills.append(skill)

    if rejected_skills:
        note = f"Rejected unsupported skills: {', '.join(rejected_skills)}."
        notes = f"{notes} {note}".strip()
        logger.warning(
            "Rejected %d invented skills for consultant_id=%s: %s",
            len(rejected_skills), consultant.id, rejected_skills,
        )

    resume_data["skills"] = validated_skills
    resume_data["generation_notes"] = notes
    return resume_data, notes


def _build_download_url(requirement_id: int, file_type: str) -> str:
    """Build the download endpoint URL for a file type (pdf or docx)."""
    return f"{BASE_URL}/api/consultant/requirements/{requirement_id}/resume/download/{file_type}"


def _build_download_urls(requirement_id: int) -> dict:
    """
    Build fresh download URLs.
    Frontend spec: 'fresh presigned URLs generated on every fetchResumeData call'
    and 'staleTime: 0 — NO URL caching allowed per spec'.
    URLs expire in 24h (displayed in DownloadButtonGroup component).
    """
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    return {
        "pdfUrl": "",
        "docxUrl": _build_download_url(requirement_id, "docx"),
        "expiresAt": expires_at,
    }


def _build_resume_data_dto(
    generated: GeneratedResume,
    requirement: Requirement,
) -> dict:
    """
    Build ResumeDataDTO matching frontend types/index.ts:
    { requirementId, requirementRole, clientName, jdText,
      atsScore, atsBreakdown, skillMatch, downloadUrls,
      generationAttempts, generated }
    """
    return {
        "requirementId": str(requirement.id),
        "requirementRole": requirement.role,
        "clientName": requirement.client or "",
        "jdText": requirement.job_description or "",
        "atsScore": float(generated.ats_score or 0),
        "atsBreakdown": {
            "keywordMatch": float(generated.ats_keyword_score or 0),
            "roleTitleMatch": float(generated.ats_role_score or 0),
            "formatScore": float(generated.ats_format_score or 0),
        },
        "skillMatch": {
            "matched": generated.ats_matched_keywords or [],
            "missing": generated.ats_missing_keywords or [],
        },
        "downloadUrls": _build_download_urls(requirement.id),
        "generationAttempts": generated.generation_attempt,
        "generated": True,
        "template": generated.template or "classic",
    }


def _build_generate_result_dto(
    generated: GeneratedResume,
    requirement_id: int,
) -> dict:
    """
    Build GenerateResumeResultDTO matching frontend types/index.ts:
    { requirementId, atsScore, atsBreakdown, skillMatch,
      downloadUrls, generationAttempts }
    """
    return {
        "requirementId": str(requirement_id),
        "atsScore": float(generated.ats_score or 0),
        "atsBreakdown": {
            "keywordMatch": float(generated.ats_keyword_score or 0),
            "roleTitleMatch": float(generated.ats_role_score or 0),
            "formatScore": float(generated.ats_format_score or 0),
        },
        "skillMatch": {
            "matched": generated.ats_matched_keywords or [],
            "missing": generated.ats_missing_keywords or [],
        },
        "downloadUrls": _build_download_urls(requirement_id),
        "generationAttempts": generated.generation_attempt,
        "template": generated.template or "classic",
    }


async def _run_generation_pipeline(
    db: AsyncSession,
    consultant: Consultant,
    requirement: Requirement,
    match: RequirementConsultantMatch,
    current_user: User,
    attempt: int = 1,
    template: str = "classic",
) -> GeneratedResume:
    """
    Full Phase 6 pipeline per doc flow:
    AI Tailor → Validate → ATS Score → if <80 retry once → DOCX → PDF → store
    Max attempts: 3 (matching frontend MAX_ATTEMPTS = 3).
    """
    # Load experiences (batch — no N+1)
    exp_result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    experiences = exp_result.scalars().all()

    matched_skills = match.matched_skills or []
    missing_skills = match.missing_skills or []

    logger.info(
        "AI resume generation: consultant_id=%s requirement_id=%s attempt=%d",
        consultant.id, requirement.id, attempt,
    )

    # Release read transaction before calling Anthropic/S3 so idle_in_transaction_session_timeout cannot fire.
    await db.commit()

    # ── Step 1: Call AI ───────────────────────────────────────────────────
    resume_data = await _call_ai_tailoring(
        consultant, experiences, requirement, matched_skills, missing_skills, db
    )

    # ── Step 2: Validate — reject invented skills ─────────────────────────
    resume_data, generation_notes = _validate_resume_output(resume_data, consultant)

    # ── Step 3: Build resume text for ATS scoring ─────────────────────────
    resume_text_parts = [
        resume_data.get("summary", ""),
        " ".join(resume_data.get("skills", [])),
        requirement.role,
    ]
    for exp in resume_data.get("experience", []):
        resume_text_parts.append(exp.get("role", ""))
        resume_text_parts.append(" ".join(exp.get("bullets", [])))
    resume_text = " ".join(resume_text_parts)

    # ── Step 4: ATS score ─────────────────────────────────────────────────
    jd_skills = matched_skills + missing_skills
    ats_total, kw_score, role_score, fmt_score, ats_matched, ats_missing = _ats_score(
        jd_skills, resume_text, requirement.role
    )
    logger.info("ATS score=%s attempt=%d consultant_id=%s", ats_total, attempt, consultant.id)

    # ── Step 5: One retry if below threshold (per doc Task 3) ─────────────
    if ats_total < ATS_PASS_THRESHOLD and attempt < MAX_GENERATION_ATTEMPTS:
        logger.info("ATS %s < %s — retrying (attempt %d)", ats_total, ATS_PASS_THRESHOLD, attempt + 1)
        return await _run_generation_pipeline(
            db, consultant, requirement, match, current_user, attempt=attempt + 1, template=template
        )

    final_status = "READY" if ats_total >= ATS_PASS_THRESHOLD else "NEEDS_REVIEW"
    if final_status == "NEEDS_REVIEW":
        logger.warning(
            "ATS %s < %s after %d attempts — NEEDS_REVIEW consultant_id=%s",
            ats_total, ATS_PASS_THRESHOLD, attempt, consultant.id,
        )

    # ── Step 6: Build filename (Task 5) ──────────────────────────────────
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
    # base_filename_with_ext ends in .pdf per doc — strip for DOCX variant
    base_stem = base_filename_with_ext.removesuffix(".pdf")

    # ── Step 7: Generate DOCX ─────────────────────────────────────────────
    # BUG FIX ("need all in DOCX only for consistency"): this used to also
    # run _convert_to_pdf() (LibreOffice) and upload a second PDF artifact
    # right after — that's a second lossy conversion step (per the same
    # reasoning already applied to resume_router.py's Resume model: DOCX
    # preserves template formatting, a LibreOffice PDF conversion doesn't
    # reliably), plus a whole extra failure mode ("Install LibreOffice on
    # the server for PDF generation") for a file nothing downstream
    # actually needs once DOCX is the only supported format. DOCX is now
    # the only artifact this pipeline produces.
    try:
        docx_path = await _generate_docx_to_s3(resume_data, template, consultant.id, requirement.id, base_stem)
        logger.info("DOCX uploaded to Spaces: %s", docx_path)
    except Exception as exc:
        logger.error("DOCX generation failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to generate DOCX: {exc}")

    # ── Step 9: Mark previous versions non-final ─────────────────────────
    await db.execute(
        update(GeneratedResume)
        .where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement.id,
            GeneratedResume.is_final == True,
        )
        .values(is_final=False)
    )

    # ── Step 10: Save generated_resume record ────────────────────────────
    generated = GeneratedResume(
        consultant_id=consultant.id,
        requirement_id=requirement.id,
        created_by_user_id=current_user.id,
        ai_model=ANTHROPIC_MODEL,
        generation_notes=generation_notes,
        generation_attempt=attempt,
        resume_content=resume_data,
        ats_score=ats_total,
        ats_keyword_score=kw_score,
        ats_role_score=role_score,
        ats_format_score=fmt_score,
        ats_matched_keywords=ats_matched,
        ats_missing_keywords=ats_missing,
        docx_path=str(docx_path),
        pdf_path=None,
        pdf_url=None,
        filename=base_filename_with_ext,
        status=final_status,
        generation_status="COMPLETED" if final_status == "READY" else final_status,
        is_final=True,
        template=template,
    )
    db.add(generated)

    # ── Step 11: Update resume status ────────────────────────────────────
    # resume_status is independent of `status` now — this only ever tracks
    # resume-generation progress. It never overwrites `status`, so the
    # matching engine's MATCHING/APPLIED/REJECTED/NOT_ELIGIBLE state can't
    # be clobbered by a resume being generated, and vice versa.
    match.resume_status = "READY_TO_APPLY" if final_status == "READY" else "RESUME_GENERATED"

    await db.commit()
    await db.refresh(generated)

    logger.info(
        "Generation complete: id=%s ats=%s status=%s match_status=%s resume_status=%s",
        generated.id, ats_total, final_status, match.status, match.resume_status,
    )
    return generated

