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
from phase3 import _extract_text_from_docx
from contact_format import format_us_phone, normalize_linkedin_url
from permission_service import RECRUITER_CAN_TARGET_ANY_CONSULTANT
from .schemas import *

_regen_in_flight: set[int] = set()


_JD_SCORE_SKIP_KEYS = {"missing_skills", "generation_notes", "job_description", "ats_score", "ats", "jd_skills",
                       "jd_added", "ai_job", "generated_by"}


AI_RESUME_MIN_BASE_MATCH = int(os.getenv("AI_RESUME_MIN_BASE_MATCH", "25"))
# Resume rows in these states are AI jobs, not resumes — hidden from lists.
AI_JOB_STATUSES = ("ai_queued", "ai_running", "ai_failed")
# Too common as plain words to police in AI-written text.
_AI_VOCAB_SKIP = {"go", "ts", "js", "ml", "es6", "rest", "apis", "spring", "s3", "lambda", "sso", "iac",
                  "web services", "version control", "restful", "elt", "jpa", "adf", "aks", "eks", "mcp",
                  "chef", "puppet", "cursor", "windsurf", "hive", "oracle", "tableau", "apex", "elk",
                  "dns", "dhcp", "c", "r", "sql", "excel"}


_GEN_FAILED_STATUSES = ("ai_failed", "failed_generation", "failed_upload")
# An AI job nobody has touched for this long is dead (cron stopped/crashed):
# it no longer blocks a new generation.
AI_JOB_STALE_MINUTES = int(os.getenv("AI_JOB_STALE_MINUTES", "10"))


def _recruiter_target_scope(recruiter_id):
    """Scope for a consultant the recruiter explicitly targets (Apply flow:
    resume list / generate / upload / open by id)."""
    if RECRUITER_CAN_TARGET_ANY_CONSULTANT:
        return true()
    return _recruiter_consultant_scope(recruiter_id)


def _recruiter_consultant_scope(recruiter_id):
    """
    SQL condition (on Consultant) for "this consultant is currently
    assigned to this recruiter".

    BUG FIX ("unassigned consultants still show for the recruiter in
    Pending Applications / My Resumes / Apply / All Requirements"): admin
    unassign doesn't delete the RecruiterConsultant row, it sets
    is_active = False (phase_users_repository.unassign). The recruiter
    checks in this file ignored is_active, so an unassigned consultant
    still counted as assigned. They also OR'd in the legacy
    Consultant.sales_recruiter_user_id, which no screen can change, so an
    unassign could never take effect for those consultants.

    Now:
      - an ACTIVE RecruiterConsultant row  -> assigned
      - the legacy sales_recruiter_user_id -> assigned ONLY if there is no
        RecruiterConsultant row at all for this pair (i.e. it has never
        been managed from the assignment screens). Once an admin assigns
        or unassigns, the assignment row is the single source of truth.
    Matches what the rest of the app already does (permission_service,
    matching_router, main.py all require is_active == True).
    """
    any_mapping_for_pair = (
        select(RecruiterConsultant.id)
        .where(
            RecruiterConsultant.recruiter_id == recruiter_id,
            RecruiterConsultant.consultant_id == Consultant.id,
        )
        .exists()
    )
    return or_(
        Consultant.id.in_(
            select(RecruiterConsultant.consultant_id).where(
                RecruiterConsultant.recruiter_id == recruiter_id,
                RecruiterConsultant.is_active == True,
            )
        ),
        and_(
            Consultant.sales_recruiter_user_id == recruiter_id,
            ~any_mapping_for_pair,
        ),
    )


async def _get_resume_for_user(db: AsyncSession, resume_id: int, current_user: User):
    if current_user.role == "ADMIN":
        result = await db.execute(select(Resume).where(Resume.id == resume_id, Resume.deleted_at.is_(None)))
        return result.scalar_one_or_none()
    elif current_user.role == "RECRUITER":
        consultant_users_query = select(Consultant.user_id).where(
            _recruiter_target_scope(current_user.id)
        )
        result = await db.execute(select(Resume).where(
            Resume.id == resume_id,
            Resume.deleted_at.is_(None),
            or_(
                Resume.user_id == current_user.id,
                Resume.user_id.in_(consultant_users_query)
            )
        ))
        return result.scalar_one_or_none()
    else:
        result = await db.execute(select(Resume).where(
            Resume.id == resume_id, Resume.user_id == current_user.id, Resume.deleted_at.is_(None)
        ))
        return result.scalar_one_or_none()


async def _resolve_target_user(
    request_user_id: Optional[int],
    current_user: User,
    db: AsyncSession,
):
    """Resolve which consultant we're generating for, honoring the
    ADMIN/RECRUITER "generate on behalf of" path. Shared by the /generate
    endpoint and the /completeness pre-check so they never drift apart.

    BUG FIX: this never checked that a RECRUITER was actually assigned to
    the target consultant — any recruiter could pass any user_id in the
    request/URL and this would happily resolve it. That's how a recruiter
    could reach the "Generate Resume" page and even get as far as the
    completeness check for a consultant who then failed to load on the
    Consultant Detail page ("may not be assigned to you") — two different
    endpoints enforcing two different rules for the same relationship.
    _get_resume_for_user() above already has the correct check (a
    consultant counts as assigned via EITHER the legacy single
    sales_recruiter_user_id FK OR the RecruiterConsultant join table) —
    reuse that same rule here so every recruiter-facing endpoint in this
    file agrees on who's assigned to whom.
    """
    target_user_id = current_user.id
    target_user = current_user
    if request_user_id and current_user.role in ("ADMIN", "RECRUITER"):
        target_user_id = request_user_id
        target_user_result = await db.execute(select(User).where(User.id == target_user_id))
        target_user = target_user_result.scalar_one_or_none()
        if not target_user:
            raise HTTPException(status_code=404, detail="Target user not found")

        if current_user.role == "RECRUITER":
            assigned_consultant = await db.execute(
                select(Consultant.id).where(
                    Consultant.user_id == target_user_id,
                    _recruiter_target_scope(current_user.id),
                )
            )
            if not assigned_consultant.scalar_one_or_none():
                raise HTTPException(status_code=403, detail="This consultant is not assigned to you.")

    if target_user.role != "CONSULTANT":
        raise HTTPException(status_code=403, detail="Resumes can only be generated for consultants.")

    return target_user_id, target_user


async def _build_resume_info(
    target_user: User,
    db: AsyncSession,
    experience_ids: Optional[List[int]] = None,
):
    """Assemble the resume_info payload (skills/experience/education/etc.)
    used both to actually call the AI and to check profile completeness."""
    consultant_res = await db.execute(select(Consultant).where(Consultant.user_id == target_user.id))
    consultant = consultant_res.scalars().first()

    profile_experiences = []
    if consultant:
        exp_results = await db.execute(select(ConsultantExperience).where(ConsultantExperience.consultant_id == consultant.id).order_by(ConsultantExperience.sort_order))
        profile_experiences = exp_results.scalars().all()

    explicit_experiences = []
    if experience_ids and consultant:
        # SE-7: only this consultant's own entries, whatever ids were sent.
        exp_results = await db.execute(select(ConsultantExperience).where(
            ConsultantExperience.id.in_(experience_ids),
            ConsultantExperience.consultant_id == consultant.id,
        ))
        explicit_experiences = exp_results.scalars().all()

    # Merge avoiding duplicates
    all_exps = {exp.id: exp for exp in profile_experiences}
    for exp in explicit_experiences:
        all_exps[exp.id] = exp

    # Chronological (current/most recent first) — see experience_order.py.
    # Also covers explicitly selected experience_ids, which were loaded in
    # no particular order.
    merged_exps = sort_experiences_chronologically(all_exps.values())

    manual_exp_entries = []
    for exp in merged_exps:
        bullets = []
        if exp.responsibilities:
            bullets.extend([b.strip() for b in exp.responsibilities.split('\n') if b.strip()])
        if exp.achievements:
            bullets.extend([b.strip() for b in exp.achievements.split('\n') if b.strip()])

        # "Technologies:" bullet removed — the field was dropped from the
        # Work Experience form (duplicates Skills), so old values must not
        # keep surfacing in generated resumes.

        start_str = exp.start_date.strftime("%b %Y") if exp.start_date else ""
        end_str = "Present" if exp.is_present else (exp.end_date.strftime("%b %Y") if exp.end_date else "")
        date_str = f"{start_str} - {end_str}".strip(" -")

        # BUG FIX: this used to send ONLY a combined "dates" string (e.g.
        # "Jan 2020 - Present"), but the AI is asked to RETURN separate
        # "start"/"end" fields — forcing it to re-parse and split a
        # combined string on its own instead of just carrying forward
        # values it was already given cleanly. Sending both the combined
        # string (kept for any code that still reads it) AND explicit
        # start/end/is_present makes it far more likely a past role's
        # real end date survives the AI round-trip correctly.
        manual_exp_entries.append({
            "title": exp.role_title,
            "company": exp.client_name,
            "dates": date_str,
            "start": start_str,
            "end": end_str,
            "is_present": bool(exp.is_present),
            "location": exp.location or "",
            "project": exp.project_title or "",
            "bullets": bullets
        })

    # Use resume_info if available, else build a basic profile from db
    import copy
    resume_info = copy.deepcopy(target_user.resume_info) if target_user.resume_info else {
        "full_name": target_user.full_name or target_user.email.split('@')[0],
        "email": target_user.email,
        "experience": []
    }

    if "experience" not in resume_info:
        resume_info["experience"] = []

    # Prepend profile experiences so they are processed as most relevant/recent
    # De-duplicate: the same job can exist both in the profile experience
    # (ConsultantExperience) and in the stored resume_info blob. Keep the
    # profile entry and drop the stored copy when company + title match, so
    # a role is never sent to the AI (and printed on the resume) twice.
    def _exp_key(e):
        return (
            re.sub(r"\W+", "", str(e.get("company") or e.get("employer") or e.get("client") or "")).lower(),
            re.sub(r"\W+", "", str(e.get("title") or e.get("role") or e.get("role_title") or "")).lower(),
        )
    _profile_keys = {_exp_key(e) for e in manual_exp_entries if any(_exp_key(e))}
    _stored_exp = [
        e for e in resume_info["experience"]
        if not (isinstance(e, dict) and _exp_key(e) in _profile_keys)
    ]
    resume_info["experience"] = manual_exp_entries + _stored_exp

    # BUG FIX ("admin edit and consultant profile edit — every change
    # should update the json too"): this used to only ever BACKFILL a gap
    # — if resume_info's stored blob (frozen from initial signup/import)
    # already had ANY non-blank value for a field, an edit made afterward
    # through either the admin's User Management screen or the
    # consultant's own profile screen (both of which write the real
    # Consultant/User columns, never this blob directly) was silently
    # invisible to AI-tailored resume generation — same bug already fixed
    # for full_name below, now applied consistently to every identity/
    # contact field the real Consultant/User row is the source of truth
    # for. `location` was missing from this sync entirely — admin editing
    # "Current Location" never reached resume_info at all, at any point,
    # gap or not.
    #
    # title/preferred_roles and skills are intentionally left as
    # fill-gap-only: resume_info.title can be a deliberate per-resume
    # override of the broader preferred_roles field, and skills are
    # already kept in sync separately (phase_users_service.py merges
    # primary/secondary skill edits into resume_info["skills"] directly
    # at admin-save time).
    if consultant:
        def _blank(key: str) -> bool:
            val = resume_info.get(key)
            return val is None or (isinstance(val, str) and not val.strip())

        if consultant.linkedin_url:
            resume_info["linkedin"] = consultant.linkedin_url
        if consultant.phone:
            resume_info["phone"] = consultant.phone
        if consultant.full_name:
            resume_info["full_name"] = consultant.full_name
        if consultant.email:
            resume_info["email"] = consultant.email
        if consultant.current_location:
            resume_info["location"] = consultant.current_location
        if consultant.education:
            resume_info["education"] = consultant.education
        if consultant.total_experience_years is not None:
            resume_info["years_experience"] = float(consultant.total_experience_years)
        if _blank("title") and _blank("target_role") and _blank("target_title") and consultant.preferred_roles:
            resume_info["title"] = consultant.preferred_roles
        if not resume_info.get("skills") and not resume_info.get("tech_stack") and not resume_info.get("technical_proficiencies") and consultant.primary_skills:
            resume_info["skills"] = [s.strip() for s in consultant.primary_skills.split(",") if s.strip()]
        # Same Professional Summary the Base Resume shows
        # (build_base_resume_content) — generated resume reuses it as-is.
        # No saved summary = none on the generated resume either (no auto text).

    return resume_info


async def _queue_ai_resume(request: "ResumeCreateRequest", target_user_id: int, resume_info: dict, db: AsyncSession,
                           current_user: Optional[User] = None):
    """AI tailoring step 1 (backend, no AI): 25% gate on the BASE resume's JD
    skill match, build the draft (real profile + JD skills in the skill
    table), save it as 'ai_queued' with everything the cron job needs."""
    if not request.requirement_id:
        raise HTTPException(status_code=422, detail={"message": "AI tailoring needs a requirement.", "code": "no_requirement"})

    from phase6 import build_skill_matchers, skill_match_score, skill_match_terms
    jd_skills, jd_role = await _requirement_jd_skills(db, request.requirement_id)

    # Candidate's REAL text: stored base resume + every string in the profile.
    base_text = (await db.execute(
        select(Consultant.base_resume_text).where(Consultant.user_id == target_user_id)
    )).scalar_one_or_none() or ""
    parts: list = []
    _flatten_resume_text(resume_info, parts)
    real_text = (base_text + " " + " ".join(p for p in parts if isinstance(p, str)))

    # Same number the Apply dropdown shows for "Base Resume".
    base_pct, base_matched, base_missing = (0, [], [])
    if jd_skills:
        base_pct, base_matched, base_missing = skill_match_score(
            build_skill_matchers(jd_skills), base_text if base_text.strip() else real_text
        )
        if base_pct < AI_RESUME_MIN_BASE_MATCH:
            raise HTTPException(status_code=422, detail={
                "message": (f"Low fit: the base resume matches {base_pct}% of this JD's skills. "
                            f"AI tailoring needs {AI_RESUME_MIN_BASE_MATCH}% or more."),
                "code": "low_fit",
                "base_match": base_pct,
                "min_match": AI_RESUME_MIN_BASE_MATCH,
            })

    # Draft = real profile + JD skills in the skill table (no template points).
    gen_skills = list(dict.fromkeys([*(request.jd_skills or []), *jd_skills]))
    generated_data, _rl, _usage = await asyncio.to_thread(
        generate_tailored_resume,
        resume_info,
        request.job_description or "General Role",
        request.target_role,
        gen_skills,
        True,  # skills_only
    )
    generated_data = dict(generated_data)
    if current_user is not None:
        generated_data["generated_by"] = _generated_by(current_user)
    generated_data["ai_job"] = {
        "status": "queued",
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "base_match": base_pct,
        "base_matched": base_matched,
        "base_missing": base_missing,
        "jd_terms": [[s, t] for s, t in skill_match_terms(jd_skills)],
        "forbidden_terms": _ai_forbidden_terms(real_text),
        "target_role": request.target_role or jd_role,
    }

    new_resume = Resume(
        user_id=target_user_id,
        requirement_id=request.requirement_id,
        title=request.title,
        target_role=request.target_role,
        job_description=request.job_description,
        data=generated_data,
        status="ai_queued",
        ats_score=None,
        template=request.template or "classic",
    )
    db.add(new_resume)
    await db.commit()
    await db.refresh(new_resume)
    return new_resume


def _flatten_resume_text(value, out: list) -> None:
    """Collect every string in a resume's data JSON (summary, skills,
    experience bullets, ...) except bookkeeping keys."""
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            if k not in _JD_SCORE_SKIP_KEYS:
                _flatten_resume_text(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _flatten_resume_text(v, out)


async def _requirement_jd_skills(db: AsyncSession, requirement_id: int):
    """(jd_skills, role) for a requirement — same skill sources resume
    generation uses: parsed_fields.skills + whole-word skills in the JD."""
    from models import Requirement
    from phase3 import _detect_skills as _p3_detect, _SKILL_ALIASES as _p3_aliases
    from skill_augment import verify_detected_skills
    req_row = (await db.execute(
        select(Requirement).where(Requirement.id == requirement_id)
    )).scalar_one_or_none()
    if req_row is None:
        return [], ""
    parsed = []
    if isinstance(req_row.parsed_fields, dict):
        raw = req_row.parsed_fields.get("skills")
        if isinstance(raw, (list, tuple)):
            parsed = [str(s).strip() for s in raw if s and str(s).strip()]
        elif isinstance(raw, str):
            parsed = [s.strip() for s in re.split(r"[,;|\n]", raw) if s.strip()]
    jd_text = req_row.job_description or ""
    detected = verify_detected_skills(jd_text, _p3_detect(jd_text), _p3_aliases)
    seen, skills = set(), []
    for s in [*parsed, *detected]:
        key = s.lower()
        if key not in seen and len(s) <= 40:
            seen.add(key)
            skills.append(s)
    return skills, (req_row.role or "")


def _ai_tool_groups() -> list:
    """Every known tool/skill as a group of its names (phase3 aliases +
    skill_augment KB), e.g. {"ci/cd", "ci/cd pipelines", "cicd"}."""
    from phase3 import _SKILL_ALIASES
    from skill_augment import KB, kb_lookup
    groups: dict = {}
    for canon, aliases in _SKILL_ALIASES.items():
        key = (kb_lookup(canon) or canon).lower()
        groups.setdefault(key, set()).update([canon.lower(), *[a.lower() for a in aliases]])
    for canon, e in KB.items():
        groups.setdefault(str(canon).lower(), set()).update(
            [str(canon).lower(), *[str(a).lower() for a in (e.get("aliases") or [])]]
        )
    return [{t.strip() for t in g if t and t.strip()} for g in groups.values()]


def _ai_forbidden_terms(real_text: str) -> list:
    """Names of tools the candidate has NOT used anywhere in their real
    profile — an AI-written point naming one of these is dropped by the cron.
    A tool counts as used when ANY of its names appears ("CI/CD automation"
    allows "CI/CD pipelines")."""
    low = (real_text or "").lower()

    def present(t: str) -> bool:
        return t in low and re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9+#])", low) is not None

    out = set()
    for names in _ai_tool_groups():
        if any(present(t) for t in names if len(t) >= 2):
            continue
        out.update(t for t in names if len(t) >= 2 and t not in _AI_VOCAB_SKIP)
    return sorted(out)


async def _existing_generated_resume(db: AsyncSession, user_id: int, requirement_id: int,
                                     expire_stale: bool = False):
    """Newest live generated resume for this consultant + requirement, or None.
    A stale AI job (queued/running, untouched for AI_JOB_STALE_MINUTES) doesn't
    count; with expire_stale=True it is also marked ai_failed, so the cron
    can't still run it after a new generation was started."""
    r = (await db.execute(
        select(Resume)
        .where(
            Resume.user_id == user_id,
            Resume.requirement_id == requirement_id,
            Resume.status.notin_(_GEN_FAILED_STATUSES),
            Resume.deleted_at.is_(None),
        )
        .order_by(Resume.created_at.desc())
        .limit(1)
    )).scalars().first()
    if r is not None and r.status in ("ai_queued", "ai_running"):
        touched = r.updated_at or r.created_at
        if touched is not None and touched.tzinfo is None:
            touched = touched.replace(tzinfo=timezone.utc)
        if touched is not None and datetime.now(timezone.utc) - touched > timedelta(minutes=AI_JOB_STALE_MINUTES):
            if expire_stale:
                d = dict(r.data or {})
                d["ai_job"] = {**(d.get("ai_job") or {}), "status": "failed",
                               "error": f"Timed out — not processed within {AI_JOB_STALE_MINUTES} minutes"}
                r.data = d
                r.status = "ai_failed"
                await db.commit()
            return None
    return r


def _generated_by(user: User) -> dict:
    """Who pressed Generate — stored in resume.data["generated_by"]."""
    return {
        "user_id": user.id,
        "name": getattr(user, "full_name", None) or getattr(user, "email", None) or "",
        "role": getattr(user, "role", None) or "",
    }


def _existing_generated_info(r: Resume) -> dict:
    """What the 'already generated' alert shows."""
    data = r.data or {}
    by = data.get("generated_by") or {}
    job = data.get("ai_job") or {}
    return {
        "id": r.id,
        "title": r.title,
        "status": r.status,  # draft | completed | generating | ai_queued | ai_running ...
        "state": ("generating" if r.status in ("ai_queued", "ai_running")
                  else "draft" if r.status == "draft" else "completed"),
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "generated_by_name": by.get("name"),
        "generated_by_role": by.get("role"),
        "ats_score": r.ats_score,
        "jd_match": job.get("tailored_match", r.ats_score),
    }


def _score_resume_vs_jd(resume_text: str, matchers: list):
    """JD skill match % for one resume (phase6.skill_match_score):
    JD skills found ÷ JD skills, whole-word + aliases, no free points.
    `matchers` comes from phase6.build_skill_matchers(jd_skills), built once."""
    from phase6 import skill_match_score
    pct, matched, missing = skill_match_score(matchers, resume_text)
    return pct, len(matched), missing


async def _add_profile_flags(db, rows):
    """Adds profile_complete / profile_percent / profile_missing to each
    consultant row (one batched query), so the Apply and compose screens can
    block sending applications until the profile is 100% complete. A failed
    check leaves the rows unflagged (screens treat missing as 'unknown')."""
    ids = [r["consultant_id"] for r in rows if r.get("consultant_id")]
    if not ids:
        return rows
    try:
        from sqlalchemy import func as _func
        from phase3 import profile_completeness_checks, PROFILE_COMPLETE_MIN_PCT
        exp = dict((await db.execute(
            select(ConsultantExperience.consultant_id, _func.count())
            .where(ConsultantExperience.consultant_id.in_(ids))
            .group_by(ConsultantExperience.consultant_id)
        )).all())
        cons = (await db.execute(
            select(Consultant, User.resume_info)
            .outerjoin(User, User.id == Consultant.user_id)
            .where(Consultant.id.in_(ids))
        )).all()
        info = {}
        for c, ri in cons:
            checks = profile_completeness_checks(c, exp.get(c.id, 0), ri)
            pct = sum(w for _, w, ok in checks if ok)
            info[c.id] = (pct, [label for label, _, ok in checks if not ok])
        for r in rows:
            got = info.get(r.get("consultant_id"))
            if got is not None:
                r["profile_percent"] = got[0]
                r["profile_missing"] = got[1]
                r["profile_complete"] = got[0] >= PROFILE_COMPLETE_MIN_PCT
    except Exception as e:
        print(f"[resume_router] profile completeness flags failed: {e}")
    return rows


async def _with_applied_flag(db, requirement_id, rows, matched_ids=None):
    """Adds already_applied (SENT application or queued send for THIS
    requirement + THAT consultant), apply_open (their time to apply has not
    passed) and matched (consultant is matched to this
    requirement) to each consultant row."""
    _m = matched_ids or set()
    for r in rows:
        r["matched"] = r.get("consultant_id") in _m
    await _add_profile_flags(db, rows)
    if not requirement_id or not rows:
        return rows
    from models import Application, EmailQueue, Requirement, RequirementConsultantMatch
    from permission_service import is_open_for_application
    ids = [r["consultant_id"] for r in rows if r.get("consultant_id")]
    applied = set()
    if ids:
        res = await db.execute(
            select(Application.consultant_id).where(
                Application.requirement_id == requirement_id,
                Application.consultant_id.in_(ids),
                Application.status == "SENT",
            )
        )
        applied |= {x[0] for x in res.all()}
        res = await db.execute(
            select(EmailQueue.consultant_id).where(
                EmailQueue.requirement_id == requirement_id,
                EmailQueue.consultant_id.in_(ids),
                EmailQueue.status.in_(["QUEUED", "PROCESSING", "SENDING"]),
            )
        )
        applied |= {x[0] for x in res.all()}
    matched_at = dict((await db.execute(
        select(RequirementConsultantMatch.consultant_id, RequirementConsultantMatch.created_at).where(
            RequirementConsultantMatch.requirement_id == requirement_id,
            RequirementConsultantMatch.consultant_id.in_(ids),
        )
    )).tuples().all())
    job_dates = (await db.execute(
        select(Requirement.received_date, Requirement.created_at).where(Requirement.id == requirement_id)
    )).first() or (None, None)
    for r in rows:
        r["already_applied"] = r.get("consultant_id") in applied
        r["apply_open"] = is_open_for_application(matched_at.get(r.get("consultant_id")), *job_dates)
    return rows


__all__ = ['_regen_in_flight', '_JD_SCORE_SKIP_KEYS', 'AI_RESUME_MIN_BASE_MATCH', 'AI_JOB_STATUSES', '_AI_VOCAB_SKIP', '_GEN_FAILED_STATUSES', 'AI_JOB_STALE_MINUTES', '_recruiter_target_scope', '_recruiter_consultant_scope', '_get_resume_for_user', '_resolve_target_user', '_build_resume_info', '_queue_ai_resume', '_flatten_resume_text', '_requirement_jd_skills', '_ai_tool_groups', '_ai_forbidden_terms', '_existing_generated_resume', '_generated_by', '_existing_generated_info', '_score_resume_vs_jd', '_add_profile_flags', '_with_applied_flag']