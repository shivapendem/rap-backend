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
from .schemas import (
    EducationEntryResponse, ExperienceMonthYear, ExperienceResponse, ProfileResponse,
    normalize_preferred_locations, normalize_preferred_locations_or_none,
)

_base_sync_in_progress: set[int] = set()
_base_sync_dirty: set[int] = set()
_base_sync_with_experience: set[int] = set()


_rematch_in_progress: set[int] = set()
_rematch_dirty: set[int] = set()



ALLOWED_RESUME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB


PROFILE_COMPLETE_MIN_PCT = 100


_SKILL_ALIASES: dict[str, list[str]] = {
    "Python": ["python", "python3"],
    "Java": ["java", "core java"],
    "JavaScript": ["javascript", "js", "es6"],
    "TypeScript": ["typescript", "ts"],
    "C#": ["c#", "csharp"],
    "Go": ["golang", "go"],
    "React": ["react", "react.js", "reactjs"],
    "Angular": ["angular", "angularjs"],
    "Vue.js": ["vue", "vue.js", "vuejs"],
    "Next.js": ["next.js", "nextjs"],
    "Node.js": ["node.js", "nodejs"],
    "FastAPI": ["fastapi"],
    "Django": ["django"],
    "Flask": ["flask"],
    "Spring Boot": ["spring boot", "springboot"],
    "PostgreSQL": ["postgresql", "postgres"],
    "MySQL": ["mysql"],
    "MongoDB": ["mongodb", "mongo"],
    "Redis": ["redis"],
    "Elasticsearch": ["elasticsearch"],
    "AWS": ["aws", "amazon web services"],
    "Azure": ["azure", "microsoft azure"],
    "GCP": ["gcp", "google cloud"],
    "Docker": ["docker"],
    "Kubernetes": ["kubernetes", "k8s"],
    "Terraform": ["terraform"],
    "CI/CD": ["ci/cd", "cicd"],
    "REST API": ["rest api", "restful"],
    "GraphQL": ["graphql"],
    "Microservices": ["microservices"],
    "Machine Learning": ["machine learning", "ml"],
    "SQL": ["sql"],
    "Kafka": ["kafka", "apache kafka"],
    "Spark": ["spark", "apache spark", "pyspark"],
    "Airflow": ["airflow", "apache airflow"],
    "Tailwind": ["tailwind", "tailwindcss"],
    "Redux": ["redux"],
    "SAP": ["sap"],
    "Salesforce": ["salesforce", "sfdc"],
    "ServiceNow": ["servicenow"],
    "Linux": ["linux", "ubuntu"],
    "Ansible": ["ansible"],
    "Jenkins": ["jenkins"],
}

_ALIAS_MAP: dict[str, str] = {
    alias.lower(): canonical
    for canonical, aliases in _SKILL_ALIASES.items()
    for alias in aliases
}

_ALIAS_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9+#])"), canonical)
    for alias, canonical in _ALIAS_MAP.items()
]



_REMATCH_FIELDS = {
    "primarySkills", "workAuth", "employmentTypes", "preferredRoles",
    "preferredLocations", "totalExperienceYears", "location", "title",
}

# Per-field out-of-order guard for PATCH (bounded in-process LRU). Independent fields
# never block each other; only an OLDER write to the SAME field is dropped.
from collections import OrderedDict as _OrderedDict
_PATCH_FIELD_SEQ_MAX = 10000
_PATCH_FIELD_SEQ: _OrderedDict[tuple, int] = _OrderedDict()


def _trigger_consultant_rematch(consultant_id: int) -> None:
    """Queue a background rematch for a consultant after profile fields in
    _REMATCH_FIELDS change, coalescing rapid consecutive edits."""
    if consultant_id in _rematch_in_progress:
        _rematch_dirty.add(consultant_id)
        return

    async def _rematch_in_background(cid: int):
        from database import AsyncSessionLocal
        from sqlalchemy import text
        try:
            while True:
                _rematch_dirty.discard(cid)
                async with AsyncSessionLocal() as bg_session:
                    await bg_session.execute(
                        text("""
                            UPDATE requirement_consultant_matches
                            SET score_breakdown = score_breakdown - '_version'
                            WHERE consultant_id = :cid
                              AND status NOT IN ('APPLIED', 'REJECTED')
                        """),
                        {"cid": cid},
                    )
                    await bg_session.execute(
                        text("""
                            UPDATE requirements
                            SET status = 'REMATCH_REQUESTED'
                            WHERE status NOT IN ('CLOSED', 'REJECTED', 'REMATCH_REQUESTED', 'REMATCHING')
                        """)
                    )
                    await bg_session.commit()
                if cid not in _rematch_dirty:
                    break
        except Exception as e:
            logger.error("Background consultant rematch failed for consultant_id=%s: %s", cid, e)
            from error_logger import log_db_error
            await log_db_error(
                stage="background_consultant_rematch",
                error=e,
                source_type="consultant",
                source_id=str(cid),
            )
        finally:
            _rematch_in_progress.discard(cid)

    try:
        loop = asyncio.get_running_loop()
        _rematch_in_progress.add(consultant_id)
        loop.create_task(_rematch_in_background(consultant_id))
    except RuntimeError:
        pass


def _trigger_base_resume_sync(consultant_id: int, include_experience: bool = False) -> None:
    """PERF: rebuild the consultant's base resume (and, for experience edits,
    resume_info["experience"]) in the background AFTER the save is committed,
    so saves reply immediately. Same coalescing as _trigger_consultant_rematch:
    several saves in a row (e.g. Edit User's two calls) cost at most 2 runs.
    Call only after db.commit() — the background session reads committed data."""
    if include_experience:
        _base_sync_with_experience.add(consultant_id)

    async def _sync_in_background(cid: int):
        from database import AsyncSessionLocal
        from resume_router import sync_base_resume_text
        try:
            while True:
                _base_sync_dirty.discard(cid)
                with_exp = cid in _base_sync_with_experience
                _base_sync_with_experience.discard(cid)
                # sync_base_resume_text() stages the new text and then schedules
                # the DOCX rebuild/upload through a BackgroundTasks object. We are
                # already in a background job (no request, so no FastAPI-provided
                # one), so hand it our own and run it ourselves AFTER the commit
                # below. Without this it took its "no BackgroundTasks" fallback:
                # a warning on every save plus a second, separate task that was
                # not ordered after this commit.
                post_commit_tasks = BackgroundTasks()
                async with AsyncSessionLocal() as bg_session:
                    c = (await bg_session.execute(
                        select(Consultant).where(Consultant.id == cid)
                    )).scalars().first()
                    if c:
                        await sync_base_resume_text(bg_session, c, None, post_commit_tasks)
                        if with_exp:
                            await _sync_experience_into_resume_info(bg_session, c)
                        await bg_session.commit()
                # DB session is released first so the (slow) DOCX build / S3 upload
                # doesn't hold a pooled connection.
                await post_commit_tasks()
                if cid not in _base_sync_dirty:
                    break
        except Exception as e:
            logger.error("Background base resume sync failed for consultant_id=%s: %s", cid, e)
            from error_logger import log_db_error
            await log_db_error(
                stage="background_base_resume_sync",
                error=e,
                source_type="consultant",
                source_id=str(cid),
            )
        finally:
            _base_sync_in_progress.discard(cid)

    if consultant_id in _base_sync_in_progress:
        _base_sync_dirty.add(consultant_id)
    else:
        _base_sync_in_progress.add(consultant_id)
        asyncio.create_task(_sync_in_background(consultant_id))


def _require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires role: {list(roles)}",
        )


async def _get_consultant_or_404(db: AsyncSession, consultant_id: int) -> Consultant:
    result = await db.execute(select(Consultant).where(Consultant.id == consultant_id))
    c = result.scalars().first()
    if not c:
        raise HTTPException(status_code=404, detail="Consultant not found")
    return c


async def _assert_recruiter_mapped(db: AsyncSession, recruiter_id: int, consultant_id: int) -> None:
    result = await db.execute(
        select(RecruiterConsultant).where(
            RecruiterConsultant.recruiter_id == recruiter_id,
            RecruiterConsultant.consultant_id == consultant_id,
            RecruiterConsultant.is_active == True,
        )
    )
    if not result.scalars().first():
        raise HTTPException(status_code=403, detail="Consultant not assigned to this recruiter")


async def _get_consultant_for_user(db: AsyncSession, user: User) -> Consultant:
    """Return the Consultant row linked to a CONSULTANT-role user."""
    result = await db.execute(select(Consultant).where(Consultant.user_id == user.id))
    c = result.scalars().first()
    if not c:
        raise HTTPException(status_code=404, detail="Consultant profile not found for this user")
    return c


async def _sync_experience_into_resume_info(db: AsyncSession, consultant: Consultant) -> None:
    """Keep User.resume_info["experience"] in sync with the real
    ConsultantExperience rows whenever they change.

    BUG FIX ("add experience is not updating in json"): the merge in
    phase_users_service.py's update_consultant() already keeps
    resume_info in sync for every OTHER consultant-editable field
    (skills, education, phone, location, linkedin, years, preferred
    roles) the moment any of them changes — but Experience is managed
    through this completely separate table/endpoint set and never went
    through that merge at all. Adding/editing/deleting/reordering an
    entry updated the real ConsultantExperience rows fine, and actual
    resume generation already picks them up correctly (see
    resume_router.py's _build_resume_info, which queries this table
    fresh every time) — but the raw "Resume Info (JSON)" field shown on
    the admin/consultant profile screens kept showing whatever was there
    before, since nothing here ever touched it. Rebuilds the full
    experience list from the current rows and persists it — same
    one-field merge shape, leaving every other resume_info key
    (summary, certifications, etc.) untouched.
    """
    if not consultant.user_id:
        return
    user_result = await db.execute(select(User).where(User.id == consultant.user_id))
    linked_user = user_result.scalars().first()
    if not linked_user:
        return

    from resume_router import _format_month_year

    exp_result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    experience_list = []
    # Chronological (current/most recent first) — see experience_order.py.
    for exp in sort_experiences_chronologically(exp_result.scalars().all()):
        bullets = [b for b in (exp.responsibilities, exp.achievements) if b]
        experience_list.append({
            "id": str(exp.id),
            "title": exp.role_title or "",
            "company": exp.client_name or "",
            "start": _format_month_year(exp.start_date) if exp.start_date else "",
            "end": "Present" if exp.is_present else (_format_month_year(exp.end_date) if exp.end_date else ""),
            "is_present": bool(exp.is_present),
            "location": exp.location or "",
            "project": exp.project_title or "",
            "bullets": bullets,
            "technologies": exp.technologies or [],
        })

    existing_info = dict(linked_user.resume_info or {})
    existing_info["experience"] = experience_list
    linked_user.resume_info = existing_info


async def _resolve_experience_consultant(
    db: AsyncSession, current_user: User, user_id: Optional[int] = None,
) -> Consultant:
    """Resolve which consultant's experience is being managed.

    BUG FIX ("consultant has all fields filled but resume still won't
    generate — 'Add Experience' keeps showing"): every experience
    endpoint below was hard-locked to CONSULTANT-role, self-only
    (_require_role(current_user, "CONSULTANT") + _get_consultant_for_user
    on current_user, with no way to target anyone else) — there was
    literally no path for an admin or recruiter to add Experience on a
    consultant's behalf anywhere in the app, even though the exact same
    admin/recruiter "apply on behalf of" flow that requires Experience to
    generate a resume exists. A consultant who hadn't filled in their own
    Experience yet had no way to get past this check at all from the
    admin side. Reuses resume_router.py's _resolve_target_user so this
    endpoint enforces the identical "who can act on whose behalf" rule
    resume generation already does (ADMIN: any consultant; RECRUITER:
    only their assigned consultants) — not a new, separately-drifting
    permission rule.
    """
    if user_id is None:
        _require_role(current_user, "CONSULTANT")
        return await _get_consultant_for_user(db, current_user)

    from resume_router import _resolve_target_user
    _, target_user = await _resolve_target_user(user_id, current_user, db)
    return await _get_consultant_for_user(db, target_user)


def has_professional_summary(resume_info) -> bool:
    """Profile completeness: True when the consultant has written a Professional
    Summary (User.resume_info "summary" or "career_objective"; the editor may
    store HTML, so tags / &nbsp; are stripped before checking for real text)."""
    if not isinstance(resume_info, dict):
        return False
    for key in ("summary", "career_objective"):
        val = resume_info.get(key)
        if isinstance(val, str):
            text = re.sub(r"<[^>]*>", " ", val).replace("&nbsp;", " ")
            if text.strip():
                return True
    return False


def profile_completeness_checks(c, experience_count: int, resume_info) -> list:
    """[(label, weight, done)] -- the single definition of the profile
    completeness weights (skills 25, summary 5, experience 25, employment type
    20, work authorization 15, location 10). Labels match the profile page."""
    return [
        ("Skills", 25, bool((c.primary_skills or "").strip())),
        ("Professional Summary", 5, has_professional_summary(resume_info)),
        ("Experience", 25, experience_count > 0),
        ("Employment Type", 20, bool(c.preferred_employment_types)),
        ("Work Authorization", 15, bool((c.work_authorization or "").strip())),
        ("Location", 10, len((c.current_location or "").strip()) >= 2),
    ]


async def consultant_profile_completeness(db: AsyncSession, c: Consultant):
    """(percent, [missing labels]) for a consultant, same numbers as the
    profile page. Used to block sending applications below 100%."""
    exp_count = (await db.execute(
        select(func.count()).select_from(ConsultantExperience).where(ConsultantExperience.consultant_id == c.id)
    )).scalar_one() or 0
    resume_info = None
    if c.user_id:
        resume_info = (await db.execute(
            select(User.resume_info).where(User.id == c.user_id)
        )).scalar_one_or_none()
    checks = profile_completeness_checks(c, exp_count, resume_info)
    return sum(w for _, w, ok in checks if ok), [label for label, _, ok in checks if not ok]


def profile_incomplete_message(name, pct: int, missing: list) -> str:
    who = name or "This candidate"
    return (
        f"{who}'s profile is {pct}% complete. Missing: {', '.join(missing)}. "
        "Complete the profile (100%) before sending applications."
    )


async def _consultant_to_profile_response(
    db: AsyncSession,
    c: Consultant,
    experience_count: int = 0,
    *,
    include_resume_size: bool = True,
    preloaded_resume_info: Optional[Dict[str, Any]] = None,
    preloaded_ats_score: Optional[float] = None,
    has_preloaded_ats: bool = False,
    preloaded_active_apps_count: Optional[int] = None,
) -> ProfileResponse:
    # BUG FIX: title/summary/education/linkedin have no Consultant
    # column — read them from the linked User.resume_info JSON instead,
    # the same blob update_own_profile now writes them into.
    if preloaded_resume_info is not None:
        resume_info: Dict[str, Any] = preloaded_resume_info
    else:
        resume_info = {}
        if c.user_id:
            user_result = await db.execute(select(User.resume_info).where(User.id == c.user_id))
            resume_info = user_result.scalar_one_or_none() or {}
    """Map ORM Consultant → ProfileResponse matching frontend ConsultantProfileDTO."""
    primary = [s.strip() for s in (c.primary_skills or "").split(",") if s.strip()]
    emp_types = c.preferred_employment_types or []

    # PERF FIX ("taking long time to save"): base_resume_file_path is set
    # for virtually every consultant — the background auto-regeneration in
    # resume_router.py's sync_base_resume_text writes it on every profile
    # save, not just a manual override upload. get_s3_file_metadata() calls
    # boto3's SYNCHRONOUS head_object() with no await/thread offload —
    # inside this async function that blocks the entire event loop for the
    # duration of a real network round-trip to Spaces, on every profile
    # fetch, and it was ALSO running as part of the save request itself
    # (update_own_profile/update_consultant_by_id both build their response
    # through this same function). Two fixes:
    #   1. include_resume_size=False on the save endpoints below skips the
    #      S3 call entirely — the person just saved, a moment-stale resume
    #      size is fine, and this removes a whole network round-trip from
    #      the save path (the biggest win for perceived save speed).
    #   2. Everywhere else that still needs it (GET profile, list_consultants)
    #      now runs it via asyncio.to_thread so it no longer blocks every
    #      OTHER concurrent request while it waits on Spaces.
    resume = None
    if c.base_resume_file_path:
        fname = Path(c.base_resume_file_path).name
        size_bytes = 0
        if include_resume_size:
            from s3_service import get_s3_file_metadata
            size_bytes, _content_type = await asyncio.to_thread(get_s3_file_metadata, c.base_resume_file_path)
            size_bytes = size_bytes or 0
        resume = {
            "filename": fname,
            "uploadedAt": c.updated_at.isoformat() if c.updated_at else datetime.utcnow().isoformat(),
            "sizeBytes": size_bytes,
        }

    # BUG FIX: was `float(c.ats_score or 0)` — Consultant.ats_score is a
    # column that is never written anywhere in the codebase (only ever read
    # here and in phase_users_service.py), so it was permanently stuck at
    # its default of 0 and every "ATS Score" in the UI showed 0. The real,
    # meaningful ATS score lives per-generated-resume (Resume.ats_score,
    # written by phase6.py/resume_router.py whenever a tailored resume is
    # built). Use the consultant's most recently generated resume's score
    # instead — same signal the resume screens already show.
    if has_preloaded_ats:
        latest_ats_score = preloaded_ats_score
    elif c.user_id:
        latest_resume_result = await db.execute(
            select(Resume.ats_score)
            .where(Resume.user_id == c.user_id, Resume.ats_score.isnot(None))
            .order_by(Resume.created_at.desc())
            .limit(1)
        )
        latest_ats_score = latest_resume_result.scalar_one_or_none()
    else:
        latest_ats_score = None

    # BUG FIX: profileCompleteness and activeApplicationsCount were not
    # returned by this endpoint at all — ConsultantCard (recruiter roster
    # grid) and the recruiter/admin detail pages hardcoded both to 0 on the
    # frontend with a comment noting the backend gap. Completeness formula
    # mirrors ProfileCompletenessBar.tsx / phase_users_service.py so every
    # screen agrees on the same number. Active apps = applications actually
    # SENT for this consultant (same definition phase_users_service.py uses
    # for total_applications_sent).
     
    completeness = 0
    if (c.primary_skills or "").strip():
        completeness += 25  # Skills
    if has_professional_summary(resume_info):
        completeness += 5  # Professional Summary
    if experience_count > 0:
        completeness += 25  # Experience
    if c.preferred_employment_types:
        completeness += 20  # Employment type
    if (c.work_authorization or "").strip():
        completeness += 15  # Work auth
    if len((c.current_location or "").strip()) >= 2:
        completeness += 10  # Location

    if preloaded_active_apps_count is not None:
        active_applications_count = preloaded_active_apps_count
    else:
        active_apps_result = await db.execute(
            select(func.count()).select_from(Application).where(
                Application.consultant_id == c.id, Application.status == "SENT"
            )
        )
        active_applications_count = active_apps_result.scalar_one() or 0

    return ProfileResponse(
        id=str(c.id),
        userId=c.user_id,
        fullName=c.full_name,
        email=c.email,
        location=c.current_location,
        phone=c.phone,
        # Prefer the real Consultant.linkedin_url column (what admin edits
        # write to) — fall back to the legacy resume_info blob only for
        # rows saved before this endpoint wrote the column directly.
        # BUG FIX: `c.linkedin_url or resume_info.get(...)` treated an
        # explicitly-cleared LinkedIn URL (admin/consultant blanked the
        # field, leaving "") the same as "never set" — Python's `or` falls
        # through on any falsy value, not just None — so clearing the field
        # would silently resurrect old, stale data from the legacy blob
        # instead of showing empty. Only fall back when the column is
        # genuinely unset (None), which only happens for rows saved before
        # this column existed.
        linkedInUrl=c.linkedin_url if c.linkedin_url is not None else resume_info.get("linkedin"),
        primarySkills=primary,
        workAuth=c.work_authorization,
        employmentTypes=emp_types,
        resume=resume,
        experienceCount=experience_count,
        gmailConnected=c.gmail_connected,
        baseResumeUploaded=bool(c.base_resume_file_path),
        atsScore=float(latest_ats_score) if latest_ats_score is not None else 0.0,
        status=c.status,
        preferredRoles=c.preferred_roles,
        preferredLocations=normalize_preferred_locations_or_none(c.preferred_locations),
        resume_info=resume_info,
        title=resume_info.get("title"),
        summary=resume_info.get("summary"),
        # Prefer the real Consultant.education column (what admin now
        # edits) — fall back to the legacy resume_info blob only for rows
        # saved before update_own_profile started writing the column too.
        education=c.education if c.education is not None else resume_info.get("education", []),
        resumeRichText=c.resume_rich_text,
        totalExperienceYears=float(c.total_experience_years) if c.total_experience_years is not None else None,
        availabilityStatus=c.availability_status,
        createdAt=c.created_at.isoformat() if c.created_at else None,
        profileCompleteness=completeness,
        activeApplicationsCount=active_applications_count,
    )


async def _sync_experience_side_effects(db, consultant, background_tasks) -> None:
    """After an experience add/edit/delete is COMMITTED: rebuild the base
    resume + resume_info in the background (the save replies immediately)."""
    _trigger_base_resume_sync(consultant.id, include_experience=True)


def _exp_to_response(e: ConsultantExperience) -> ExperienceResponse:
    """Map ORM ConsultantExperience → ExperienceResponse matching frontend ExperienceDTO."""
    start_date = None
    if e.start_date:
        start_date = ExperienceMonthYear(month=e.start_date.month, year=e.start_date.year)

    end_date = None
    if not e.is_present and e.end_date:
        end_date = ExperienceMonthYear(month=e.end_date.month, year=e.end_date.year)

    return ExperienceResponse(
        id=str(e.id),
        clientName=e.client_name,
        implementationPartner=e.implementation_partner,
        projectTitle=e.project_title,
        roleTitle=e.role_title,
        startDate=start_date,
        endDate=end_date,
        isPresent=e.is_present,
        location=e.location,
        workMode=e.work_mode,
        workModeDetail=e.work_mode_detail,
        technologies=e.technologies or [],
        responsibilities=e.responsibilities,
        achievements=e.achievements,
        sortOrder=e.sort_order,
    )


def _save_resume_file(file_bytes: bytes, consultant_id: int, original_filename: str, content_type: str) -> str:
    """Upload file to S3, return the S3 key."""
    import io
    ext_map = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/pdf": ".pdf",
    }
    ext = ext_map.get(content_type, ".bin")
    s3_key = f"uploads/resumes/{consultant_id}/{uuid.uuid4().hex}{ext}"
    uploaded = upload_file_to_s3(
        io.BytesIO(file_bytes),
        s3_key,
        content_type,
    )

    if not uploaded:
        raise RuntimeError(f"Failed to upload resume to DigitalOcean Spaces: {s3_key}")

    return s3_key


def _delete_file_if_exists(path: str) -> None:
    if not path:
        return
    p = Path(path)
    if p.exists() and p.is_file():
        p.unlink()
        return
    try:
        from s3_service import delete_file_from_s3
        delete_file_from_s3(path)
    except Exception as exc:
        logger.warning("Failed to delete S3 object %s: %s", path, exc)


def _extract_text_from_docx(file_bytes: bytes) -> str:
    try:
        from docx import Document
        doc = Document(io.BytesIO(file_bytes))
        parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    if cell.text.strip():
                        parts.append(cell.text.strip())
        text = "\n".join(parts)
        return text.replace("\x00", "").replace("\u0000", "")
    except Exception as exc:
        logger.warning("DOCX text extraction failed: %s", exc)
        return ""


def _extract_text_from_pdf(file_bytes: bytes) -> str:
    try:
        import pdfplumber
        parts = []
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    parts.append(text.strip())
        extracted = "\n".join(parts)
        return extracted.replace("\x00", "").replace("\u0000", "")
    except Exception as exc:
        logger.warning("PDF text extraction failed: %s", exc)
        return ""


def _extract_resume_text(file_bytes: bytes, content_type: str) -> str:
    text = ""
    if "wordprocessingml" in content_type or content_type == "application/docx":
        text = _extract_text_from_docx(file_bytes)
    elif content_type == "application/pdf":
        text = _extract_text_from_pdf(file_bytes)
    return text.replace("\x00", "").replace("\u0000", "")


def _generate_temp_password(length: int = 12) -> str:
    """Generate a random temporary password containing upper, lower, and digit chars."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            any(c.islower() for c in pwd)
            and any(c.isupper() for c in pwd)
            and any(c.isdigit() for c in pwd)
        ):
            return pwd


def _hash_password(password: str) -> str:
    """
    Hash a password for storage. Prefers auth.py's own hasher, so the login
    flow (auth.py) verifies it with the exact same algorithm/config it was
    hashed with; falls back to a local passlib bcrypt context only if
    auth.py doesn't expose one.
    """
    try:
        from auth import get_password_hash
        return get_password_hash(password)
    except ImportError:
        pass
    try:
        from passlib.context import CryptContext
        return CryptContext(schemes=["bcrypt"], deprecated="auto").hash(password)
    except ImportError:
        raise RuntimeError(
            "No password hasher available for admin_create_consultant() — "
            "add get_password_hash() to auth.py, or install passlib[bcrypt]."
        )


def _set_password_on_user(user: User, hashed_password: str) -> None:
    """
    Set the hashed password on a new User instance. The exact column name
    isn't referenced anywhere else in this file, so this checks the common
    candidates on the mapped class rather than guessing — update the
    candidate list if your User model uses a different name.
    """
    for candidate in ("hashed_password", "password_hash", "password"):
        if hasattr(User, candidate):
            setattr(user, candidate, hashed_password)
            return
    raise RuntimeError(
        "Could not find a password column on the User model (checked "
        "hashed_password/password_hash/password) — update "
        "_set_password_on_user() in phase3.py with the correct column name."
    )


def _detect_skills(text: str) -> list[str]:
    """Return canonical skill names found in text, ordered by first appearance."""
    if not text:
        return []
    lower = text.lower()
    found: dict[str, int] = {}
    for pat, canonical in _ALIAS_PATTERNS:
        m = pat.search(lower)
        if m is not None and (canonical not in found or m.start() < found[canonical]):
            found[canonical] = m.start()
    return [k for k, _ in sorted(found.items(), key=lambda x: x[1])]


def _resolve_employment_types(existing: Optional[List[str]], cleaned: List[str]) -> List[str]:
    return cleaned if cleaned else (existing or [])


def _apply_profile_fields(consultant: Consultant, payload: BaseModel, sent: set) -> None:
    """Write ONLY the fields present in the request onto the Consultant row."""
    if "fullName" in sent:
        consultant.full_name = payload.fullName
    if "location" in sent:
        consultant.current_location = payload.location
    if "phone" in sent:
        consultant.phone = payload.phone
    if "linkedInUrl" in sent:
        consultant.linkedin_url = payload.linkedInUrl
    if "primarySkills" in sent:
        consultant.primary_skills = ", ".join(payload.primarySkills)
    if "workAuth" in sent:
        consultant.work_authorization = payload.workAuth
    if "employmentTypes" in sent:
        consultant.preferred_employment_types = _resolve_employment_types(
            consultant.preferred_employment_types, payload.employmentTypes
        )
    if "preferredRoles" in sent:
        consultant.preferred_roles = payload.preferredRoles
    if "preferredLocations" in sent:
        consultant.preferred_locations = payload.preferredLocations
    if "totalExperienceYears" in sent:
        consultant.total_experience_years = payload.totalExperienceYears
    if "education" in sent:
        consultant.education = [e.model_dump() for e in payload.education]
    if "resumeRichText" in sent:
        consultant.resume_rich_text = payload.resumeRichText


def _merge_resume_info(info: Dict[str, Any], payload: BaseModel, sent: set) -> None:
    """Merge ONLY the sent fields into User.resume_info (keys FIELD_CHECKS expects)."""
    mapping = {
        "fullName": "full_name", "phone": "phone", "linkedInUrl": "linkedin",
        "location": "location", "title": "title", "summary": "summary",
        "totalExperienceYears": "years_experience", "primarySkills": "skills",
    }
    for field, key in mapping.items():
        if field in sent:
            info[key] = getattr(payload, field)
    if "education" in sent:
        info["education"] = [e.model_dump() for e in payload.education]


async def _profile_version(db: AsyncSession, consultant: Consultant) -> str:
    """Cheap change marker: newest updated_at of Consultant, linked User and
    experience rows (+count for deletes). Clients refetch only on change."""
    parts = [consultant.updated_at]
    if consultant.user_id:
        parts.append((await db.execute(
            select(User.updated_at).where(User.id == consultant.user_id)
        )).scalar_one_or_none())
    exp_max, exp_count = (await db.execute(
        select(func.max(ConsultantExperience.updated_at), func.count())
        .where(ConsultantExperience.consultant_id == consultant.id)
    )).one()
    parts.append(exp_max)
    newest = max((p for p in parts if p is not None), default=None)
    return f"{newest.isoformat() if newest else '0'}|{exp_count}"


async def _profile_version_fast(db: AsyncSession, consultant_filter) -> Optional[str]:
    """Same marker string as _profile_version(), computed in ONE narrow query
    (no full Consultant row load, no separate User / experience round-trips).
    Returns None when no consultant matches the filter (caller raises 404)."""
    exp_max_sq = (
        select(func.max(ConsultantExperience.updated_at))
        .where(ConsultantExperience.consultant_id == Consultant.id)
        .correlate(Consultant)
        .scalar_subquery()
    )
    exp_count_sq = (
        select(func.count())
        .select_from(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == Consultant.id)
        .correlate(Consultant)
        .scalar_subquery()
    )
    row = (await db.execute(
        select(Consultant.updated_at, User.updated_at, exp_max_sq, exp_count_sq)
        .select_from(Consultant)
        .outerjoin(User, User.id == Consultant.user_id)
        .where(consultant_filter)
        .limit(1)
    )).first()
    if row is None:
        return None
    cons_updated, user_updated, exp_max, exp_count = row
    newest = max((p for p in (cons_updated, user_updated, exp_max) if p is not None), default=None)
    return f"{newest.isoformat() if newest else '0'}|{exp_count}"


__all__ = ['_base_sync_in_progress', '_base_sync_dirty', '_base_sync_with_experience', '_rematch_in_progress', '_rematch_dirty', 'ALLOWED_RESUME_TYPES', 'MAX_RESUME_BYTES', 'PROFILE_COMPLETE_MIN_PCT', '_SKILL_ALIASES', '_ALIAS_MAP', '_ALIAS_PATTERNS', '_REMATCH_FIELDS', '_PATCH_FIELD_SEQ_MAX', '_PATCH_FIELD_SEQ', '_trigger_consultant_rematch', '_trigger_base_resume_sync', '_require_role', '_get_consultant_or_404', '_assert_recruiter_mapped', '_get_consultant_for_user', '_sync_experience_into_resume_info', '_resolve_experience_consultant', 'has_professional_summary', 'profile_completeness_checks', 'consultant_profile_completeness', 'profile_incomplete_message', '_consultant_to_profile_response', '_sync_experience_side_effects', '_exp_to_response', '_save_resume_file', '_delete_file_if_exists', '_extract_text_from_docx', '_extract_text_from_pdf', '_extract_resume_text', '_generate_temp_password', '_hash_password', '_set_password_on_user', '_detect_skills', '_resolve_employment_types', '_apply_profile_fields', '_merge_resume_info', '_profile_version', '_profile_version_fast']
